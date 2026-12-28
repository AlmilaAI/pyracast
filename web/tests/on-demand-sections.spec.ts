import { effectChoice, writeTitle } from "./support/plant-screens";
import { errorBody } from "./support/errors";
import { isMarked, markDocument } from "./support/session";
import { expect, test, type Page } from "./support/test";
import {
    accountWith,
    mockApi,
    paged,
    sessionIdentity,
    tenantRow,
    type AccountState,
} from "./support/workspace";

const chunks = "**/_next/static/**/*.js";
const englishCatalogue = (body: string) =>
    body.includes("Download technical details (Excel)");
const turkishCatalogue = (body: string) =>
    body.includes("Teknik bilgileri indir (Excel)");
// Code that reads the namespace's texts; a catalogue holds it as a key, not as an argument.
const readingTexts = (namespace: string) => (body: string) =>
    body.includes(`("${namespace}")`);
const appScreens = (body: string) => body.includes('("savedFiguresUnchecked")');
const inboxCode = (body: string) => body.includes('("markAllRead")');

test.afterEach(async ({ page }) => {
    await page.unrouteAll({ behavior: "ignoreErrors" });
});

// Every script is answered from the server; one that matches is held until `release`, or aborted,
// and after `release` none is.
async function interceptScript(
    page: Page,
    matches: (body: string) => boolean,
    outcome: "held" | "aborted",
) {
    let reach!: () => void;
    const reached = new Promise<void>((resolve) => (reach = resolve));
    let settle!: () => void;
    const settled = new Promise<void>((resolve) => (settle = resolve));
    let active = true;
    await page.route(chunks, async (route) => {
        if (!active) {
            await route.fallback();
            return;
        }
        const response = await route.fetch();
        const body = await response.text();
        if (active && matches(body)) {
            reach();
            if (outcome === "aborted") {
                await route.abort("internetdisconnected");
                return;
            }
            await settled;
        }
        await route.fulfill({ response, body });
    });
    return {
        reached,
        release: () => {
            active = false;
            settle();
        },
    };
}

function scriptBodies(page: Page) {
    const bodies: Promise<string>[] = [];
    page.on("response", (response) => {
        if (response.request().resourceType() !== "script") return;
        const body = response.text();
        // A script that arrives after the last look must not fail the test when its page closes.
        body.catch(() => {});
        bodies.push(body);
    });
    return bodies;
}

async function recordHeadings(page: Page) {
    await page.addInitScript(() => {
        const seen: string[] = [];
        Object.assign(window, { seenHeadings: seen });
        new MutationObserver(() => {
            for (const heading of document.querySelectorAll("h1, h2"))
                seen.push(heading.textContent ?? "");
        }).observe(document, {
            childList: true,
            subtree: true,
            characterData: true,
        });
    });
}

const seenHeadings = (page: Page) =>
    page.evaluate(
        () => (window as unknown as { seenHeadings: string[] }).seenHeadings,
    );

async function guestSession(page: Page, cookie?: string, baseURL?: string) {
    if (cookie)
        await page
            .context()
            .addCookies([
                { name: "pyracast_language", value: cookie, url: baseURL! },
            ]);
    const account = await mockApi(page, { anonymous: true });
    let language = "en";
    let writes = 0;
    const session = () => ({ ...sessionIdentity(account.current), language });
    await page.route("**/api/session/", (route) =>
        route.fulfill({ json: session() }),
    );
    await page.route("**/api/session/language/", async (route) => {
        writes += 1;
        language = route.request().postDataJSON().language as string;
        await route.fulfill({ json: session() });
    });
    return { writes: () => writes };
}

async function mockPlant(page: Page) {
    await mockApi(page);
    await page.route("**/plants/21/outages/", (route) =>
        route.fulfill({ json: paged([]) }),
    );
}

async function openForecast(page: Page) {
    await mockPlant(page);
    await page.goto("/app/w/1/plants/11/forecast/");
    await expect(page.getByLabel("Day", { exact: true })).toBeVisible();
}

function scriptRequests(page: Page) {
    const urls: string[] = [];
    page.on("request", (request) => {
        if (request.resourceType() === "script") urls.push(request.url());
    });
    return urls;
}

const tab = (page: Page, name: string) =>
    page.getByRole("button", { name, exact: true });

const sections = [
    {
        name: "production history with its import and editing",
        before: [],
        open: "Production",
        shown: (page: Page) =>
            page.getByRole("button", {
                name: "Upload production file",
                exact: true,
            }),
    },
    {
        name: "performance view",
        before: ["Production"],
        open: "Comparison",
        shown: (page: Page) =>
            page.getByRole("heading", {
                name: "Comparison",
                exact: true,
            }),
    },
    {
        name: "outage editing",
        before: [],
        open: "Outages",
        shown: (page: Page) =>
            page.getByRole("button", { name: "Report outage", exact: true }),
    },
    {
        name: "plant settings",
        before: [],
        open: "Settings",
        shown: (page: Page) =>
            page.getByRole("navigation", { name: "Plant settings" }),
    },
];

for (const section of sections) {
    test(`the ${section.name} loads its code when it is first opened`, async ({
        page,
    }) => {
        await openForecast(page);
        for (const name of section.before) {
            await tab(page, name).click();
            await expect(tab(page, name)).toHaveAttribute(
                "aria-current",
                "page",
            );
        }
        const requested = scriptRequests(page);
        await tab(page, section.open).click();
        await expect(section.shown(page)).toBeVisible();
        expect(requested).not.toEqual([]);
        await page
            .getByRole("navigation", { name: "Plant sections" })
            .getByRole("button", { name: "Forecast", exact: true })
            .click();
        await expect(page.getByLabel("Day", { exact: true })).toBeVisible();
        const again = scriptRequests(page);
        for (const name of [...section.before, section.open])
            await tab(page, name).click();
        await expect(section.shown(page)).toBeVisible();
        expect(again).toEqual([]);
    });
}

test("a section's code is fetched when its tab is approached, and never without a connection", async ({
    page,
    context,
}) => {
    await openForecast(page);
    const requested = scriptRequests(page);
    await context.setOffline(true);
    await tab(page, "Settings").hover();
    await tab(page, "Outages").hover();
    expect(requested).toEqual([]);
    await context.setOffline(false);
    await tab(page, "Settings").focus();
    await expect.poll(() => requested.length).toBeGreaterThan(0);
    await expect(tab(page, "Forecast")).toHaveAttribute("aria-current", "page");
});

for (const [view, namespace] of [
    ["Technical details", "PlantCode"],
    ["Licence and sales", "PlantRegime"],
] as const)
    test(`the ${view} settings fetch their code when their button is approached`, async ({
        page,
    }) => {
        await openForecast(page);
        const bodies = scriptBodies(page);
        const arrived = async () =>
            (await Promise.all(bodies)).some(readingTexts(namespace));
        await tab(page, "Settings").click();
        const views = page.getByRole("navigation", { name: "Plant settings" });
        await expect(
            views.getByRole("button", { name: "Forecast email" }),
        ).toHaveAttribute("aria-current", "page");
        expect(await arrived()).toBe(false);
        await views.getByRole("button", { name: view }).focus();
        await expect.poll(arrived).toBe(true);
        await expect(
            views.getByRole("button", { name: "Forecast email" }),
        ).toHaveAttribute("aria-current", "page");
    });

test("a member's pending requests are named beside the outages without the Inbox's code", async ({
    page,
}) => {
    await mockPlant(page);
    await page.route("**/api/tenants/", (route) =>
        route.fulfill({
            json: paged([
                tenantRow({ id: 1, name: "Sunfield Energy", role: "viewer" }),
            ]),
        }),
    );
    await page.route("**/api/tenants/1/change-requests/?*", (route) =>
        route.fulfill({ json: { ...paged([]), count: 2 } }),
    );
    await interceptScript(page, inboxCode, "aborted");
    await page.goto("/app/w/1/plants/11/outages/");
    await expect(
        page.getByRole("link", {
            name: "You have 2 requests awaiting approval",
        }),
    ).toBeVisible();
    await expect(
        page.getByRole("heading", { name: "Outages", exact: true }),
    ).toBeVisible();
});

for (const { path, heading } of [
    { path: "members", heading: "Members" },
    { path: "trash", heading: "Deleted plants" },
])
    test(`the ${heading} page opens without the Inbox's code`, async ({
        page,
    }) => {
        await mockApi(page);
        for (const list of ["members", "invitations"])
            await page.route(`**/api/tenants/1/${list}/`, (route) =>
                route.fulfill({ json: { [list]: [] } }),
            );
        const bodies = scriptBodies(page);
        await page.goto(`/app/w/1/${path}/`);
        await expect(
            page.getByRole("heading", { name: heading, level: 1, exact: true }),
        ).toBeVisible();
        const loaded = await Promise.all(bodies);
        expect(loaded.some(readingTexts("Dashboard"))).toBe(true);
        expect(loaded.some(inboxCode)).toBe(false);
    });

test("a section whose code cannot be loaded shows the page error and loads it on retry", async ({
    page,
}) => {
    await openForecast(page);
    await page.route(chunks, (route) => route.abort("internetdisconnected"));
    await tab(page, "Outages").click();
    await expect(
        page.getByRole("heading", { name: "This page could not be displayed" }),
    ).toBeVisible();
    await expect(page).toHaveURL("/app/w/1/plants/11/outages/");
    await page.unroute(chunks);
    await page.getByRole("button", { name: "Try again", exact: true }).click();
    await expect(
        page.getByRole("heading", { name: "Outages", exact: true }),
    ).toBeVisible();
    await expect(tab(page, "Outages")).toHaveAttribute("aria-current", "page");
});

test("a plant screen failure keeps the workspace navigation and offers a reload", async ({
    page,
}) => {
    await openForecast(page);
    await page.route(chunks, (route) => route.abort("internetdisconnected"));
    await tab(page, "Outages").click();
    await expect(
        page.getByRole("heading", { name: "This page could not be displayed" }),
    ).toBeVisible();
    await expect(
        page
            .getByRole("navigation", { name: "Main navigation" })
            .getByRole("button", { name: "Plants" }),
    ).toBeVisible();
    await page.evaluate(() => Object.assign(window, { failedDocument: true }));
    await page.unroute(chunks);
    await page
        .getByRole("button", { name: "Reload page", exact: true })
        .click();
    await expect(
        page.getByRole("heading", { name: "Outages", exact: true }),
    ).toBeVisible();
    expect(await page.evaluate(() => "failedDocument" in window)).toBe(false);
});

test("a link into an on-demand section opens it on the first load", async ({
    page,
}) => {
    await mockPlant(page);
    await page.goto("/app/w/1/plants/11/outages/");
    await expect(
        page.getByRole("heading", { name: "Outages", exact: true }),
    ).toBeVisible();
    await expect(tab(page, "Outages")).toHaveAttribute("aria-current", "page");
});

for (const [address, opened] of [
    [
        "/app",
        (page: Page) =>
            page.getByRole("heading", { name: "Plants", exact: true }),
    ],
    [
        "/app/w/1/plants/11/forecast/",
        (page: Page) => page.getByLabel("Day", { exact: true }),
    ],
] as const)
    test(`${address} asks for the session and the texts once, before the screens' code has arrived`, async ({
        page,
    }) => {
        const errors: string[] = [];
        page.on("pageerror", (error) => errors.push(error.message));
        await mockPlant(page);
        let reads = 0;
        await page.route("**/api/session/", (route) => {
            reads++;
            return route.fallback();
        });
        const screens = await interceptScript(page, appScreens, "held");
        const session = page.waitForResponse("**/api/session/");
        const texts = page.waitForResponse(
            async (response) =>
                response.request().resourceType() === "script" &&
                englishCatalogue(await response.text()),
        );
        await page.goto(address, { waitUntil: "commit" });
        await screens.reached;
        await Promise.all([session, texts]);
        screens.release();
        await expect(opened(page)).toBeVisible();
        expect(reads).toBe(1);
        expect(errors).toEqual([]);
    });

async function routeTurkishSession(page: Page, account: AccountState) {
    account.current = accountWith({ language_preference: "tr" });
    await page.route("**/api/session/", (route) =>
        route.fulfill({
            json: { ...sessionIdentity(account.current), language: "tr" },
        }),
    );
}

test("the plant forecast stays usable while the export dialog loads", async ({
    page,
}) => {
    const script = await interceptScript(
        page,
        readingTexts("PlantExport"),
        "held",
    );
    const dialog = page.getByRole("dialog", { name: "Export plant data" });
    try {
        await openForecast(page);
        const exportData = page.getByRole("button", { name: "Export data" });
        await exportData.click();
        await script.reached;
        await expect(
            page.getByRole("navigation", { name: "Plant sections" }),
        ).toBeVisible();
        await expect(page.getByLabel("Day", { exact: true })).toBeVisible();
        await expect(exportData).toBeFocused();
        await expect(dialog).toBeHidden();
    } finally {
        script.release();
    }
    await expect(dialog).toBeVisible();
});

test("a Turkish visit loads only the Turkish catalogue", async ({
    page,
    baseURL,
}) => {
    await page.context().addCookies([
        {
            name: "pyracast_language",
            value: "tr",
            url: baseURL!,
        },
    ]);
    const account = await mockApi(page);
    await routeTurkishSession(page, account);
    const scripts = scriptBodies(page);
    await page.goto("/app/");
    await expect(
        page.getByRole("heading", { name: "Santraller" }),
    ).toBeVisible();
    const bodies = await Promise.all(scripts);
    expect(bodies.some(turkishCatalogue)).toBe(true);
    expect(bodies.some(englishCatalogue)).toBe(false);
});

test("a language changed in another tab replaces the whole screen once its catalogue arrives", async ({
    page,
}) => {
    const account = await mockApi(page);
    await page.goto("/app/w/1/plants/11/forecast/");
    await expect(page.getByLabel("Day", { exact: true })).toBeVisible();
    await routeTurkishSession(page, account);
    await page.evaluate(() => window.dispatchEvent(new Event("focus")));
    await expect(page.getByLabel("Gün", { exact: true })).toBeVisible();
    await expect(page.locator("html")).toHaveAttribute("lang", "tr");
    await expect(tab(page, "Kesintiler")).toBeVisible();
});

test("a tab change keeps the outgoing section and marks the tabs busy until the next section's code arrives", async ({
    page,
}) => {
    await openForecast(page);
    const section = await interceptScript(page, () => true, "held");
    await tab(page, "Outages").click();
    await section.reached;
    await expect(page.getByLabel("Day", { exact: true })).toBeVisible();
    await expect(
        page.getByRole("navigation", { name: "Plant sections" }),
    ).toHaveAttribute("aria-busy", "true");
    await expect(tab(page, "Forecast")).toHaveAttribute("aria-current", "page");
    await expect(page.getByText("Loading section…")).toHaveCount(0);
    section.release();
    await expect(
        page.getByRole("heading", { name: "Outages", exact: true }),
    ).toBeVisible();
    await expect(
        page.getByRole("navigation", { name: "Plant sections" }),
    ).not.toHaveAttribute("aria-busy", "true");
});

test("a link into an on-demand section keeps the plant header, tabs and back button and announces one loading state", async ({
    page,
}) => {
    await mockPlant(page);
    const section = await interceptScript(
        page,
        readingTexts("Outages"),
        "held",
    );
    await page.goto("/app/w/1/plants/11/outages/", {
        waitUntil: "domcontentloaded",
    });
    await section.reached;
    await expect(
        page.getByRole("heading", { name: "East array", level: 1 }),
    ).toBeVisible();
    await expect(
        page.getByRole("button", { name: "← All plants", exact: true }),
    ).toBeVisible();
    await expect(tab(page, "Outages")).toHaveAttribute("aria-current", "page");
    await expect(
        page.getByRole("status").filter({ hasText: "Loading section…" }),
    ).toHaveCount(1);
    await expect(page.getByText("Loading plant…")).toHaveCount(0);
    section.release();
    await expect(
        page.getByRole("heading", { name: "Outages", exact: true }),
    ).toBeVisible();
    await expect(page.getByText("Loading section…")).toHaveCount(0);
});

for (const visit of [
    { name: "in English", cookie: undefined, turkish: false },
    { name: "in Turkish", cookie: "tr", turkish: true },
    {
        name: "when the language cookie and the session disagree",
        cookie: "en",
        turkish: true,
    },
])
    test(`the app renders without a page or console error ${visit.name}`, async ({
        page,
        baseURL,
    }) => {
        const errors: string[] = [];
        page.on("pageerror", (error) => errors.push(error.message));
        page.on("console", (message) => {
            if (message.type() === "error") errors.push(message.text());
        });
        if (visit.cookie)
            await page.context().addCookies([
                {
                    name: "pyracast_language",
                    value: visit.cookie,
                    url: baseURL!,
                },
            ]);
        const account = await mockApi(page);
        if (visit.turkish) await routeTurkishSession(page, account);
        await page.goto("/app/");
        await expect(
            page.getByRole("heading", {
                name: visit.turkish ? "Santraller" : "Plants",
                exact: true,
            }),
        ).toBeVisible();
        expect(errors).toEqual([]);
    });

test("a language hand-off shows no other language before the wanted catalogue arrives", async ({
    page,
    baseURL,
}) => {
    await guestSession(page, "en", baseURL);
    await recordHeadings(page);
    const bodies = scriptBodies(page);
    const turkish = await interceptScript(page, turkishCatalogue, "held");
    await page.goto("/app/?language=tr&signup=1", {
        waitUntil: "domcontentloaded",
    });
    await turkish.reached;
    await expect(
        page.getByRole("heading", { name: "Create account" }),
    ).toHaveCount(0);
    await expect(page.getByLabel("Email", { exact: true })).toHaveCount(0);
    turkish.release();
    await expect(
        page.getByRole("heading", { name: "Hesap oluştur" }),
    ).toBeVisible();
    expect(await seenHeadings(page)).not.toContain("Create account");
    expect((await Promise.all(bodies)).some(englishCatalogue)).toBe(false);
});

test("a language hand-off whose catalogue cannot be loaded offers the retry that loads the page again", async ({
    page,
    baseURL,
}) => {
    await guestSession(page, "en", baseURL);
    const turkish = await interceptScript(page, turkishCatalogue, "aborted");
    await page.goto("/app/?language=tr&signup=1");
    await expect(page.getByRole("main").getByRole("alert")).toHaveText(
        "Bir sorun oluştu. Tekrar deneyin.",
    );
    await expect(
        page.getByRole("heading", { name: "Create account" }),
    ).toHaveCount(0);
    turkish.release();
    await page
        .getByRole("button", { name: "Tekrar dene", exact: true })
        .click();
    await expect(
        page.getByRole("heading", { name: "Hesap oluştur" }),
    ).toBeVisible();
});

test("a language whose catalogue cannot be loaded is not saved and offers a reload", async ({
    page,
}) => {
    const session = await guestSession(page);
    const turkish = await interceptScript(page, turkishCatalogue, "aborted");
    await page.goto("/app/");
    await expect(
        page.getByRole("heading", { name: "Welcome back" }),
    ).toBeVisible();
    await page.getByLabel("Language", { exact: true }).selectOption("tr");
    await expect(page.getByRole("main").getByRole("alert")).toHaveText(
        "The language could not be loaded. Reload the page.",
    );
    await expect(page.getByLabel("Language", { exact: true })).toHaveValue(
        "en",
    );
    await expect(page.locator("html")).toHaveAttribute("lang", "en");
    expect(session.writes()).toBe(0);
    turkish.release();
    await page
        .getByRole("button", { name: "Reload page", exact: true })
        .click();
    await expect(
        page.getByRole("heading", { name: "Welcome back" }),
    ).toBeVisible();
    await expect(page.getByRole("main").getByRole("alert")).toHaveCount(0);
    await page.getByLabel("Language", { exact: true }).selectOption("tr");
    await expect(
        page.getByRole("heading", { name: "Tekrar hoş geldiniz" }),
    ).toBeVisible();
    expect(session.writes()).toBe(1);
});

test("a language chosen before signing in whose catalogue arrives afterwards is not saved for the account", async ({
    page,
}) => {
    const account = await mockApi(page, { anonymous: true });
    let language = "en";
    const written: string[] = [];
    const session = () => ({ ...sessionIdentity(account.current), language });
    await page.route("**/api/auth/browser/v1/auth/login", (route) => {
        account.current = accountWith({ language_preference: language });
        return route.fulfill({
            json: { status: 200, meta: { is_authenticated: true } },
        });
    });
    await page.route("**/api/session/", (route) =>
        route.fulfill({ json: session() }),
    );
    await page.route("**/api/session/language/", (route) => {
        language = route.request().postDataJSON().language as string;
        if (account.current)
            account.current = accountWith({ language_preference: language });
        written.push(`${account.current ? "account" : "guest"}:${language}`);
        return route.fulfill({ json: session() });
    });
    const turkish = await interceptScript(page, turkishCatalogue, "held");
    await page.goto("/app/");
    await expect(
        page.getByRole("heading", { name: "Welcome back" }),
    ).toBeVisible();
    await page.getByLabel("Language", { exact: true }).selectOption("tr");
    await turkish.reached;
    await page.getByLabel("Email", { exact: true }).fill("owner@example.test");
    await page
        .getByLabel("Password", { exact: true })
        .fill("Test-only-cobalt-79!");
    await page.locator("form").getByRole("button", { name: "Sign in" }).click();
    await expect(
        page.getByRole("heading", { name: "Plants", exact: true }),
    ).toBeVisible();
    await expect(page.locator("html")).toHaveAttribute("lang", "en");
    await page.getByRole("button", { name: "Account", exact: true }).click();
    await expect(
        page.getByRole("heading", { name: "Account", exact: true }),
    ).toBeVisible();
    // The account's own choice waits on the same held catalogue, so it is sent after anything the
    // sign-in screen's choice could still send.
    await page.getByLabel("Language", { exact: true }).selectOption("tr");
    await expect(
        page.getByRole("status").filter({ hasText: "Saving…" }),
    ).toBeVisible();
    turkish.release();
    await expect(
        page.getByRole("heading", { name: "Hesap", exact: true }),
    ).toBeVisible();
    await expect(page.getByText("Kaydediliyor…")).toHaveCount(0);
    expect(written).toEqual(["account:tr"]);
});

test("a language another tab saved clears this tab's failed save of it for good", async ({
    page,
}) => {
    const account = await mockApi(page, { anonymous: true });
    let language = "en";
    await page.route("**/api/session/", (route) =>
        route.fulfill({
            json: { ...sessionIdentity(account.current), language },
        }),
    );
    await page.route("**/api/session/language/", (route) =>
        route.fulfill({
            status: 500,
            json: errorBody("server_error", "Something went wrong. Try again."),
        }),
    );
    await page.goto("/app/");
    await expect(
        page.getByRole("heading", { name: "Welcome back" }),
    ).toBeVisible();
    await page.getByLabel("Language", { exact: true }).selectOption("tr");
    await expect(
        page.getByText("The language could not be saved. Try again."),
    ).toBeVisible();
    language = "tr";
    await page.evaluate(() => window.dispatchEvent(new Event("focus")));
    await expect(
        page.getByRole("heading", { name: "Tekrar hoş geldiniz" }),
    ).toBeVisible();
    await expect(page.getByLabel("Dil", { exact: true })).toHaveValue("tr");
    await expect(
        page.getByText("Dil kaydedilemedi. Tekrar deneyin."),
    ).toHaveCount(0);
    language = "en";
    await page.evaluate(() => window.dispatchEvent(new Event("focus")));
    await expect(
        page.getByRole("heading", { name: "Welcome back" }),
    ).toBeVisible();
    await expect(page.getByLabel("Language", { exact: true })).toHaveValue(
        "en",
    );
    await expect(
        page.getByText("The language could not be saved. Try again."),
    ).toHaveCount(0);
});

test("a language changed in another tab whose catalogue cannot be loaded is reported with a reload", async ({
    page,
}) => {
    const account = await mockApi(page);
    const turkish = await interceptScript(page, turkishCatalogue, "aborted");
    await page.goto("/app/w/1/plants/11/forecast/");
    await expect(page.getByLabel("Day", { exact: true })).toBeVisible();
    await routeTurkishSession(page, account);
    await page.evaluate(() => window.dispatchEvent(new Event("focus")));
    await expect(
        page
            .getByRole("alert")
            .filter({ hasText: "The language could not be loaded." }),
    ).toHaveText("The language could not be loaded. Reload the page.");
    await expect(page.getByLabel("Day", { exact: true })).toBeVisible();
    await expect(page.locator("html")).toHaveAttribute("lang", "en");
    turkish.release();
    await page
        .getByRole("button", { name: "Reload page", exact: true })
        .click();
    await expect(page.getByLabel("Gün", { exact: true })).toBeVisible();
});

function languageWrites(page: Page) {
    const written: string[] = [];
    page.on("request", (request) => {
        if (new URL(request.url()).pathname === "/api/session/language/")
            written.push(request.postDataJSON().language as string);
    });
    return written;
}

async function endSessionElsewhere(page: Page, account: AccountState) {
    account.current = null;
    await page.evaluate(() => window.dispatchEvent(new Event("focus")));
    await expect(
        page.getByRole("heading", { name: "Welcome back" }),
    ).toBeVisible();
}

test("a language whose catalogue cannot be loaded keeps the workspace in its language, saves nothing and offers a reload", async ({
    page,
}) => {
    await mockApi(page);
    const written = languageWrites(page);
    await interceptScript(page, turkishCatalogue, "aborted");
    await page.goto("/app/account/");
    await expect(
        page.getByRole("heading", { name: "Account", exact: true }),
    ).toBeVisible();
    await page.getByLabel("Language", { exact: true }).selectOption("tr");
    await expect(
        page
            .getByRole("alert")
            .filter({ hasText: "The language could not be loaded." }),
    ).toHaveText("The language could not be loaded. Reload the page.");
    await expect(
        page.getByRole("button", { name: "Reload page", exact: true }),
    ).toBeVisible();
    await expect(page.getByLabel("Language", { exact: true })).toHaveValue(
        "en",
    );
    await expect(page.locator("html")).toHaveAttribute("lang", "en");
    await expect(
        page.getByRole("heading", { name: "Account", exact: true }),
    ).toBeVisible();
    expect(written).toEqual([]);
});

test("a language save refused after the session ended reports nothing on the screen that replaced the workspace", async ({
    context,
    page,
}) => {
    const account = await mockApi(page);
    await page.route("**/api/session/", (route) =>
        route.fulfill({
            json: {
                ...sessionIdentity(account.current),
                language: "en",
                session_tag: account.current?.tag ?? "tag-b",
            },
        }),
    );
    // Another document of the origin that only writes the observed tag, as a tab's read does.
    const other = await context.newPage();
    await other.route("**/blank", (route) =>
        route.fulfill({ contentType: "text/html", body: "<html></html>" }),
    );
    let reach!: () => void;
    const reached = new Promise<void>((resolve) => (reach = resolve));
    let refuse!: () => void;
    const refused = new Promise<void>((resolve) => (refuse = resolve));
    await page.route("**/api/session/language/", async (route) => {
        reach();
        await refused;
        await route.fulfill({
            status: 500,
            json: errorBody("server_error", "Something went wrong. Try again."),
        });
    });
    await page.goto("/app/account/");
    await expect(
        page.getByRole("heading", { name: "Account", exact: true }),
    ).toBeVisible();
    await other.goto("/blank");
    await page.getByLabel("Language", { exact: true }).selectOption("tr");
    await reached;
    account.current = null;
    await other.evaluate(() =>
        window.localStorage.setItem("pyracast.sessionTag", "tag-b"),
    );
    await expect(
        page.getByRole("progressbar", { name: "Loading…" }),
    ).toBeVisible();
    await expect(page.getByLabel("Language", { exact: true })).toHaveCount(0);
    refuse();
    // The read that replaces the workspace is queued behind the refused save, so its screen follows it.
    await expect(
        page.getByRole("heading", { name: "Welcome back" }),
    ).toBeVisible();
    await expect(
        page.getByText("The language could not be saved. Try again."),
    ).toHaveCount(0);
    await expect(page.getByRole("main").getByRole("alert")).toHaveCount(0);
});

test("a language whose catalogue is still loading when the session ends elsewhere is not saved and the fresh document reports nothing", async ({
    page,
}) => {
    const account = await mockApi(page);
    const written = languageWrites(page);
    const turkish = await interceptScript(page, turkishCatalogue, "held");
    await page.goto("/app/account/");
    await expect(
        page.getByRole("heading", { name: "Account", exact: true }),
    ).toBeVisible();
    await markDocument(page);
    await page.getByLabel("Language", { exact: true }).selectOption("tr");
    await turkish.reached;
    await endSessionElsewhere(page, account);
    expect(await isMarked(page)).toBe(false);
    await expect(page.getByRole("main").getByRole("alert")).toHaveCount(0);
    await expect(
        page.getByRole("button", { name: "Reload page", exact: true }),
    ).toHaveCount(0);
    await expect(page.getByLabel("Language", { exact: true })).toHaveValue(
        "en",
    );
    await expect(
        page.getByRole("heading", { name: "Welcome back" }),
    ).toBeVisible();
    expect(written).toEqual([]);
    turkish.release();
});

test("a catalogue that cannot be loaded offers a retry that loads the page again", async ({
    page,
}) => {
    await mockApi(page);
    let blocked = true;
    await page.route(chunks, async (route) => {
        if (!blocked) {
            await route.fallback();
            return;
        }
        const response = await route.fetch();
        const body = await response.text();
        if (blocked && englishCatalogue(body))
            await route.abort("internetdisconnected");
        else await route.fulfill({ response, body });
    });
    await page.goto("/app/");
    await expect(page.getByRole("main").getByRole("alert")).toHaveText(
        "Something went wrong. Try again.",
    );
    blocked = false;
    await page.getByRole("button", { name: "Try again", exact: true }).click();
    await expect(
        page.getByRole("heading", { name: "Plants", exact: true }),
    ).toBeVisible();
});

test("opening Production reads import status before a file is chosen", async ({
    page,
}) => {
    await mockPlant(page);
    const reads: string[] = [];
    page.on("request", (request) => {
        if (request.url().endsWith("/production/imports/"))
            reads.push(request.method());
    });
    await page.goto("/app/w/1/plants/11/production/");
    const trigger = page.getByRole("button", {
        name: "Upload production file",
    });
    await expect(trigger).toBeVisible();
    expect(reads).toEqual(["GET"]);
    await trigger.click();
    await expect(page.locator("#production-import input")).toHaveCount(1);
    expect(reads).toEqual(["GET"]);
});

test("the open-loss prompt loads on demand on Forecast while Outages stays separate", async ({
    page,
}) => {
    const scripts = scriptBodies(page);
    let reads = 0;
    await mockPlant(page);
    await page.route("**/plants/21/outages/?scope=open_loss", (route) => {
        reads++;
        return route.fulfill({
            json: {
                ...paged(
                    reads === 1
                        ? []
                        : [
                              {
                                  id: 5,
                                  title: "Panel",
                                  revision: 1,
                                  status: "active",
                                  starts_at: "2026-11-08T21:00:00Z",
                                  effect: "reduced_capacity",
                                  available_dc_mw: 4,
                                  stations_out: [],
                                  ends_at: null,
                                  pending_request_id: null,
                                  pending_return_request_id: null,
                                  open_loss_question: "still_so",
                                  open_loss_next_ask_on: null,
                                  open_loss_answer_id: null,
                              },
                          ],
                ),
            },
        });
    });
    await page.goto("/app/w/1/plants/11/forecast/");
    await expect(page.getByLabel("Day", { exact: true })).toBeVisible();
    await expect.poll(() => reads).toBe(1);
    const loaded = await Promise.all(scripts);
    expect(loaded.some(readingTexts("OpenLosses"))).toBe(false);
    expect(loaded.some(readingTexts("Outages"))).toBe(false);
    const prompt = await interceptScript(
        page,
        readingTexts("OpenLosses"),
        "held",
    );
    await page.reload({ waitUntil: "domcontentloaded" });
    await prompt.reached;
    await expect(page.getByLabel("Day", { exact: true })).toBeVisible();
    await expect(page.getByText("Loading section…")).toHaveCount(0);
    prompt.release();
    await expect(tab(page, "Still so")).toBeVisible();
    const after = scriptBodies(page);
    await tab(page, "Outages").click();
    await expect(tab(page, "Report outage")).toBeVisible();
    expect((await Promise.all(after)).some(readingTexts("Outages"))).toBe(true);
    const broken = await interceptScript(
        page,
        readingTexts("OpenLosses"),
        "aborted",
    );
    await page.goto("/app/w/1/plants/11/forecast/", {
        waitUntil: "domcontentloaded",
    });
    await broken.reached;
    await expect(page.getByLabel("Day", { exact: true })).toBeVisible();
    await expect(tab(page, "Still so")).toHaveCount(0);
    await expect(
        page.getByText("This page could not be displayed"),
    ).toHaveCount(0);
});

test("a failed on-demand section stays on the error screen until the reader reloads", async ({
    page,
}) => {
    await openForecast(page);
    await page.route(chunks, (route) => route.abort("internetdisconnected"));
    await tab(page, "Outages").click();
    await expect(
        page.getByRole("heading", { name: "This page could not be displayed" }),
    ).toBeVisible();
    await expect(
        page.getByRole("button", { name: "Reload page", exact: true }),
    ).toBeVisible();
});

test("changing plant tabs uses browser history without a server page, supports back and forward, and still guards unsaved input", async ({
    page,
}) => {
    await openForecast(page);
    const rscRequests: string[] = [];
    page.on("request", (request) => {
        const url = new URL(request.url());
        if (request.headers().rsc === "1" || url.searchParams.has("_rsc"))
            rscRequests.push(request.url());
    });
    await tab(page, "Production").click();
    await expect(page).toHaveURL("/app/w/1/plants/11/production/");
    await expect(tab(page, "Production")).toHaveAttribute(
        "aria-current",
        "page",
    );
    await tab(page, "Outages").click();
    await expect(page).toHaveURL("/app/w/1/plants/11/outages/");
    await expect(
        page.getByRole("heading", { name: "Outages", exact: true }),
    ).toBeVisible();
    await tab(page, "Settings").click();
    await expect(page).toHaveURL("/app/w/1/plants/11/settings/");
    await expect(
        page.getByRole("navigation", { name: "Plant settings" }),
    ).toBeVisible();
    expect(rscRequests).toEqual([]);

    await page.goBack();
    await expect(page).toHaveURL("/app/w/1/plants/11/outages/");
    await expect(tab(page, "Outages")).toHaveAttribute("aria-current", "page");
    await expect(
        page.getByRole("heading", { name: "Outages", exact: true }),
    ).toBeVisible();
    await page.goBack();
    await expect(page).toHaveURL("/app/w/1/plants/11/production/");
    await expect(tab(page, "Production")).toHaveAttribute(
        "aria-current",
        "page",
    );
    await page.goForward();
    await expect(page).toHaveURL("/app/w/1/plants/11/outages/");
    await expect(tab(page, "Outages")).toHaveAttribute("aria-current", "page");
    expect(rscRequests).toEqual([]);

    await page
        .getByRole("button", { name: "Report outage", exact: true })
        .click();
    await effectChoice(page, "plant_stopped").check();
    await writeTitle(page, "Unsaved fault");
    const asked: string[] = [];
    page.once("dialog", (dialog) => {
        asked.push(dialog.type());
        void dialog.dismiss();
    });
    await tab(page, "Forecast").click();
    await expect.poll(() => asked).toEqual(["beforeunload"]);
    await expect(page).toHaveURL("/app/w/1/plants/11/outages/");
    await expect(page.getByLabel("Title")).toHaveValue("Unsaved fault");
});

test("a section chunk that fails while a newer release is served reloads onto that section, and hovering never reloads", async ({
    page,
}) => {
    await openForecast(page);
    await markDocument(page);
    let failChunk = true;
    await page.route("**/app/version/", (route) =>
        route.fulfill({
            status: 200,
            headers: { "Cache-Control": "private, no-store" },
            json: { build: "next-release-build" },
        }),
    );
    const hoverChunkFailed = Promise.withResolvers<void>();
    await page.route(chunks, async (route) => {
        if (!failChunk) return route.fallback();
        const response = await route.fetch();
        const body = await response.text();
        if (readingTexts("Outages")(body)) {
            hoverChunkFailed.resolve();
            return route.fulfill({ status: 404, body: "Not found" });
        }
        return route.fulfill({ response, body });
    });
    await tab(page, "Outages").hover();
    await hoverChunkFailed.promise;
    await expect(page).toHaveURL("/app/w/1/plants/11/forecast/");
    expect(await isMarked(page)).toBe(true);

    page.once("request", (request) => {
        if (
            request.isNavigationRequest() &&
            new URL(request.url()).pathname === "/app/w/1/plants/11/outages/"
        )
            failChunk = false;
    });
    await page.route("**/app/w/1/plants/11/outages/", (route) => {
        if (route.request().isNavigationRequest()) failChunk = false;
        return route.fallback();
    });
    await tab(page, "Outages").click();
    await expect(
        page.getByRole("heading", { name: "Outages", exact: true }),
    ).toBeVisible();
    await expect(page).toHaveURL("/app/w/1/plants/11/outages/");
    expect(await isMarked(page)).toBe(false);
});

test("a section left while its release check runs does not reload the screen now open", async ({
    page,
}) => {
    await openForecast(page);
    await markDocument(page);
    const asked = Promise.withResolvers<void>();
    const answer = Promise.withResolvers<void>();
    await page.route("**/app/version/", async (route) => {
        asked.resolve();
        await answer.promise;
        await route.fulfill({
            status: 200,
            headers: { "Cache-Control": "private, no-store" },
            json: { build: "next-release-build" },
        });
    });
    await page.route(chunks, async (route) => {
        const response = await route.fetch();
        const body = await response.text();
        return readingTexts("Outages")(body)
            ? route.fulfill({ status: 404, body: "Not found" })
            : route.fulfill({ response, body });
    });
    await tab(page, "Outages").click();
    await asked.promise;
    await page.goBack();
    await expect(page).toHaveURL("/app/w/1/plants/11/forecast/");
    const served = page.waitForResponse("**/app/version/");
    answer.resolve();
    await (await served).finished();
    await page.waitForTimeout(500);
    await expect(page).toHaveURL("/app/w/1/plants/11/forecast/");
    expect(await isMarked(page)).toBe(true);
});

import { test, expect } from "./support/test";
import { standInDisplayMode } from "./support/display-mode";
import {
    accountWith,
    mockApi,
    paged,
    sessionIdentity,
    tenantRow,
} from "./support/workspace";

async function breakSession(page: Parameters<typeof mockApi>[0]) {
    const account = await mockApi(page);
    let broken = true;
    await page.route("**/api/session/", (route) =>
        broken
            ? route.fulfill({
                  json: {
                      ...sessionIdentity(account.current),
                      user: { ...account.current?.user, username: 0 },
                  },
              })
            : route.fallback(),
    );
    return () => {
        broken = false;
    };
}

test("a workspace render failure offers a localized retry", async ({
    page,
}) => {
    const repair = await breakSession(page);
    await page.goto("/app/");
    const failure = page.getByRole("heading", {
        name: "This page could not be displayed",
        exact: true,
    });
    await expect(failure).toBeVisible();
    repair();
    await page.getByRole("button", { name: "Try again", exact: true }).click();
    await expect(
        page.getByRole("heading", { name: "Plants", exact: true }),
    ).toBeVisible();
    await expect(failure).toHaveCount(0);
});

test("the workspace failure text follows the language cookie", async ({
    page,
    baseURL,
}) => {
    await breakSession(page);
    await page
        .context()
        .addCookies([
            { name: "pyracast_language", value: "tr", url: baseURL! },
        ]);
    await page.goto("/app/");
    await expect(
        page.getByRole("heading", {
            name: "Bu sayfa görüntülenemedi",
            exact: true,
        }),
    ).toBeVisible();
    await expect(
        page.getByRole("button", { name: "Tekrar dene", exact: true }),
    ).toBeVisible();
});

test("a workspace render failure offers a reload for a window without browser controls", async ({
    page,
}) => {
    const repair = await breakSession(page);
    await page.goto("/app/");
    await expect(
        page.getByRole("heading", {
            name: "This page could not be displayed",
            exact: true,
        }),
    ).toBeVisible();
    await page.evaluate(() => Object.assign(window, { failedDocument: true }));
    repair();
    await page
        .getByRole("button", { name: "Reload page", exact: true })
        .click();
    await expect(
        page.getByRole("heading", { name: "Plants", exact: true }),
    ).toBeVisible();
    expect(await page.evaluate(() => "failedDocument" in window)).toBe(false);
});

function startScreen(page: Parameters<typeof mockApi>[0]) {
    return page.getByRole("link", {
        name: "Go to the start screen",
        exact: true,
    });
}

test("a workspace render failure leads to the start screen in a new document", async ({
    page,
}) => {
    const repair = await breakSession(page);
    await page.goto("/app/account/");
    await expect(
        page.getByRole("heading", {
            name: "This page could not be displayed",
            exact: true,
        }),
    ).toBeVisible();
    await expect(startScreen(page)).toHaveAttribute("href", "/app/");
    await page.evaluate(() => Object.assign(window, { failedDocument: true }));
    repair();
    await startScreen(page).click();
    await expect(
        page.getByRole("heading", { name: "Plants", exact: true }),
    ).toBeVisible();
    expect(await page.evaluate(() => "failedDocument" in window)).toBe(false);
});

test("a failed session read is titled and leads to the start screen", async ({
    page,
}) => {
    await mockApi(page);
    let unavailable = true;
    await page.route("**/api/session/", (route) =>
        unavailable
            ? route.fulfill({ status: 503, body: "unavailable" })
            : route.fallback(),
    );
    await page.goto("/app/");
    await expect(
        page.getByRole("heading", {
            name: "Pyracast could not be opened",
            exact: true,
        }),
    ).toBeVisible();
    await expect(
        page.getByRole("button", { name: "Try again", exact: true }),
    ).toBeVisible();
    await expect(startScreen(page)).toHaveAttribute("href", "/app/");
    unavailable = false;
    await startScreen(page).click();
    await expect(
        page.getByRole("heading", { name: "Plants", exact: true }),
    ).toBeVisible();
});

test("a failed language hand-off is titled and leads to the start screen without the language", async ({
    page,
}) => {
    await mockApi(page, { anonymous: true });
    const attempts: string[] = [];
    await page.route("**/api/session/language/", (route) => {
        attempts.push(route.request().method());
        return route.fulfill({ status: 503, body: "unavailable" });
    });
    await page.goto("/app/?language=tr&signup=1");
    await expect(
        page.getByRole("heading", {
            name: "Pyracast could not be opened",
            exact: true,
        }),
    ).toBeVisible();
    await startScreen(page).click();
    await expect(page).toHaveURL("/app/");
    await expect(
        page.getByRole("heading", { name: "Welcome back", exact: true }),
    ).toBeVisible();
    expect(attempts).toEqual(["POST"]);
});

function breakApplicationFrame(page: Parameters<typeof mockApi>[0]) {
    return page.addInitScript(() => {
        const lang = Object.getOwnPropertyDescriptor(
            HTMLElement.prototype,
            "lang",
        )!;
        Object.defineProperty(HTMLHtmlElement.prototype, "lang", {
            configurable: true,
            get() {
                return lang.get!.call(this);
            },
            set(value: string) {
                if (!sessionStorage.getItem("frameRepaired"))
                    throw new Error("The frame could not set its language.");
                lang.set!.call(this, value);
            },
        });
    });
}

function breakPublicFrame(page: Parameters<typeof mockApi>[0]) {
    return page.addInitScript(() => {
        const startsWith = Object.getOwnPropertyDescriptor(
            String.prototype,
            "startsWith",
        )!.value as (
            this: unknown,
            search: string,
            position?: number,
        ) => boolean;
        String.prototype.startsWith = function (search, position) {
            if (String(this) === location.pathname && search === "/app/")
                throw new Error("The page could not read its address.");
            return startsWith.call(this, search, position);
        };
    });
}

for (const [kind, address, breakFrame] of [
    ["an app", "/app/", breakApplicationFrame],
    ["a public", "/typo/", breakPublicFrame],
] as const)
    for (const [surface, mode, title] of [
        [
            "a browser tab",
            "browser",
            "This page could not be displayed | Pyracast",
        ],
        [
            "an installed window",
            "standalone",
            "This page could not be displayed",
        ],
    ] as const)
        test(`a failure of the frame at ${kind} address is titled for ${surface}`, async ({
            page,
        }) => {
            await standInDisplayMode(page, mode);
            await breakFrame(page);
            await mockApi(page);
            await page.goto(address);
            await expect(
                page.getByRole("button", {
                    name: "Reload page / Sayfayı yenile",
                }),
            ).toBeVisible();
            await expect(page).toHaveTitle(title);
        });

for (const [surface, mode, title] of [
    ["a browser tab", "browser", "This page could not be displayed | Pyracast"],
    ["an installed window", "standalone", "This page could not be displayed"],
] as const)
    test(`a failure of the frame under a named screen is titled for ${surface}`, async ({
        page,
    }) => {
        await standInDisplayMode(page, mode);
        await breakApplicationFrame(page);
        await page.addInitScript(() =>
            sessionStorage.setItem("frameRepaired", "yes"),
        );
        const account = await mockApi(page, {
            account: { current: accountWith({ language_preference: "en" }) },
        });
        let language = "en";
        const session = () => ({
            ...sessionIdentity(account.current),
            language,
        });
        await page.route("**/api/session/", (route) =>
            route.fulfill({ json: session() }),
        );
        await page.route("**/api/session/language/", (route) => {
            language = route.request().postDataJSON().language as string;
            account.current = accountWith({ language_preference: language });
            return route.fulfill({ json: session() });
        });
        await page.goto("/app/w/1/plants/11/forecast/");
        await expect(page).toHaveTitle(/^Forecast · East array/);
        await page.evaluate(() => sessionStorage.removeItem("frameRepaired"));
        language = "tr";
        account.current = accountWith({ language_preference: "tr" });
        await page.evaluate(() => window.dispatchEvent(new Event("focus")));
        await expect(
            page.getByRole("button", { name: "Reload page / Sayfayı yenile" }),
        ).toBeVisible();
        await expect(page).toHaveTitle(title);
    });

test("a failure of the application frame offers a document reload", async ({
    page,
}) => {
    await breakApplicationFrame(page);
    await mockApi(page);
    await page.goto("/app/");
    await expect(
        page.getByRole("heading", {
            name: "This page could not be displayed",
            exact: true,
        }),
    ).toBeVisible();
    await page.evaluate(() => {
        Object.assign(window, { failedDocument: true });
        sessionStorage.setItem("frameRepaired", "yes");
    });
    await page
        .getByRole("button", { name: "Reload page / Sayfayı yenile" })
        .click();
    await expect(
        page.getByRole("heading", { name: "Plants", exact: true }),
    ).toBeVisible();
    expect(await page.evaluate(() => "failedDocument" in window)).toBe(false);
});

for (const [role, language, missing, plants, strip] of [
    ["admin", "en", "Page not found", "Plants", "Support visit"],
    ["viewer", "tr", "Sayfa bulunamadı", "Santraller", "Destek ziyareti"],
] as const) {
    test(`a missing workspace page leads the ${role} to Plants in ${language}`, async ({
        page,
    }) => {
        const account = accountWith(role === "viewer" ? { id: 3 } : {});
        await mockApi(page, { account: { current: account } });
        await page.route("**/api/session/", (route) =>
            route.fulfill({ json: { ...sessionIdentity(account), language } }),
        );
        await page.route("**/api/tenants/", (route) =>
            route.fulfill({
                json: paged([
                    tenantRow({ id: 1, name: "Sunfield Energy", role }),
                ]),
            }),
        );
        const languages: string[] = [];
        await page.route("**/api/session/language/", (route) => {
            languages.push(route.request().method());
            return route.fallback();
        });
        await page.goto("/app/w/1/plants/11/unknown/");
        const main = page.getByRole("main");
        await expect(main).toHaveCount(1);
        await expect(main.getByRole("heading", { level: 1 })).toHaveText(
            missing,
        );
        await expect(
            page.getByRole("region", { name: strip, exact: true }),
        ).toHaveCount(0);
        const recovery = main.getByRole("link", { name: plants, exact: true });
        await expect(main.getByRole("link")).toHaveCount(1);
        await expect(recovery).toHaveAttribute("href", "/app/w/1/");
        await recovery.click();
        await expect(page).toHaveURL("/app/w/1/");
        await expect(
            main.getByRole("heading", { name: plants, exact: true, level: 1 }),
        ).toBeVisible();
        expect(languages).toEqual([]);
    });
}

test("an invalid workspace id uses the bilingual app recovery", async ({
    page,
}) => {
    await mockApi(page);
    await page.goto("/app/w/0/");
    await expect(
        page.getByRole("link", { name: "Go to the app", exact: true }),
    ).toHaveAttribute("href", "/app/");
    await expect(
        page.getByRole("link", { name: "Uygulamaya git", exact: true }),
    ).toHaveAttribute("href", "/app/");
});

function notFoundLinks(page: Parameters<typeof mockApi>[0]) {
    return {
        english: page.locator('main header[lang="en"] a'),
        turkish: page.locator('main section[lang="tr"] a'),
    };
}

test("the not-found links follow the address inside the not-found document", async ({
    page,
}) => {
    await mockApi(page);
    const response = await page.goto("/app/typo/");
    expect(response?.status()).toBe(404);
    const html = await response!.text();
    expect(html).toContain('<a href="/app/">Go to the app</a>');
    expect(html).toContain('<a href="/app/">Uygulamaya git</a>');
    await expect(
        page.getByRole("heading", { name: "Page not found", exact: true }),
    ).toBeVisible();
    const links = notFoundLinks(page);
    await expect(links.english).toHaveText("Go to the app");
    await expect(links.english).toHaveAttribute("href", "/app/");
    await expect(links.turkish).toHaveText(["Uygulamaya git"]);
    await expect(links.turkish).toHaveAttribute("href", "/app/");
    await page.evaluate(() => {
        Object.assign(window, { notFoundDocument: true });
        window.history.replaceState(null, "", "/typo/");
    });
    await expect(links.english).toHaveText("Go to the homepage");
    await expect(links.english).toHaveAttribute("href", "/");
    await expect(links.turkish).toHaveText([
        "Ana sayfaya git",
        "Hesaplayıcılar",
        "Rehberler",
    ]);
    await expect(links.turkish.nth(0)).toHaveAttribute("href", "/tr/");
    await expect(links.turkish.nth(1)).toHaveAttribute("href", "/tr/hesapla/");
    await expect(links.turkish.nth(2)).toHaveAttribute("href", "/tr/rehber/");
    await page.evaluate(() =>
        window.history.replaceState(null, "", "/app/typo/"),
    );
    await expect(links.english).toHaveText("Go to the app");
    await expect(links.english).toHaveAttribute("href", "/app/");
    await expect(links.turkish).toHaveText(["Uygulamaya git"]);
    await expect(links.turkish).toHaveAttribute("href", "/app/");
    await expect(
        page.getByRole("heading", { name: "Page not found", exact: true }),
    ).toBeVisible();
    expect(await page.evaluate(() => "notFoundDocument" in window)).toBe(true);
});

test("an unmatched app address leads back to the app without choosing a language", async ({
    page,
}) => {
    await mockApi(page);
    const languages: string[] = [];
    await page.route("**/api/session/language/", (route) => {
        languages.push(route.request().method());
        return route.fallback();
    });
    await page.goto("/app/typo/");
    await page
        .getByRole("link", { name: "Go to the app", exact: true })
        .click();
    await expect(page).toHaveURL("/app/");
    await expect(
        page.getByRole("heading", { name: "Plants", exact: true }),
    ).toBeVisible();
    expect(languages).toEqual([]);
});

test("Turkish 404 paths render Turkish-first real 404s without script even under an English preference, and reject spoofed scope headers", async ({
    browser,
    baseURL,
    request,
}) => {
    for (const missingPath of [
        "/tr/olmayan-sayfa/",
        "/tr/rehber/olmayan-rehber/",
    ]) {
        const raw = await request.get(missingPath, {
            headers: {
                "Accept-Language": "en-US,en;q=0.9",
                Cookie: "pyracast_language=en",
            },
            maxRedirects: 0,
        });
        expect(raw.status(), missingPath).toBe(404);
        expect(raw.headers()["x-robots-tag"]).toBe("noindex, nofollow");
        const html = await raw.text();
        expect(html).toContain('<html lang="tr"');
        expect(html).toContain("<title>Sayfa bulunamadı | Pyracast</title>");
        expect(html).not.toContain("/solar/motion.css");

        const context = await browser.newContext({
            baseURL,
            javaScriptEnabled: false,
            locale: "en-US",
        });
        await context.addCookies([
            { name: "pyracast_language", value: "en", url: baseURL! },
        ]);
        try {
            const page = await context.newPage();
            const response = await page.goto(missingPath);
            expect(response?.status()).toBe(404);
            await expect(page).toHaveTitle("Sayfa bulunamadı | Pyracast");
            await expect(page.locator("html")).toHaveAttribute("lang", "tr");
            await expect(page.locator('main header[lang="tr"] h1')).toHaveText(
                "Sayfa bulunamadı",
            );
            await expect(page.locator('main section[lang="en"] h2')).toHaveText(
                "Page not found",
            );
            const trLinks = page.locator('main header[lang="tr"] a');
            await expect(trLinks).toHaveText([
                "Ana sayfaya git",
                "Hesaplayıcılar",
                "Rehberler",
            ]);
            await expect(trLinks.nth(0)).toHaveAttribute("href", "/tr/");
            await expect(trLinks.nth(1)).toHaveAttribute(
                "href",
                "/tr/hesapla/",
            );
            await expect(trLinks.nth(2)).toHaveAttribute("href", "/tr/rehber/");
            await expect(
                page
                    .getByRole("banner")
                    .getByRole("link", { name: "Hesaplayıcılar", exact: true }),
            ).toBeVisible();
            await trLinks.nth(0).click();
            await expect(page).toHaveURL("/tr/");
            await expect(page.locator("html")).toHaveAttribute("lang", "tr");
        } finally {
            await context.close();
        }
    }

    // Spoofing the internal header on an English 404 cannot flip it to Turkish-first.
    const spoofed = await request.get("/typo/", {
        headers: {
            "Accept-Language": "en-US,en;q=0.9",
            "x-pyracast-not-found-locale": "tr",
        },
        maxRedirects: 0,
    });
    expect(spoofed.status()).toBe(404);
    const spoofedHtml = await spoofed.text();
    expect(spoofedHtml).toContain("<title>Page not found | Pyracast</title>");
    expect(spoofedHtml).toContain("<h1>Page not found</h1>");

    // Valid Turkish homepage still serves 200.
    const validTr = await request.get("/tr/", {
        headers: { Cookie: "pyracast_language=en" },
        maxRedirects: 0,
    });
    expect(validTr.status()).toBe(200);
});

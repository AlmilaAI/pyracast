import {
    parse,
    TYPE,
    type MessageFormatElement,
} from "@formatjs/icu-messageformat-parser";
import { createTranslator } from "next-intl";
import { test, expect, type Page } from "./support/test";
import { accessibilityViolations } from "./support/accessibility";
import {
    accountWith,
    mockApi,
    paged,
    plant,
    region,
    sessionIdentity,
} from "./support/workspace";
import { messages } from "../src/i18n/messages";
import { errorBody } from "./support/errors";

type Language = "en" | "tr";

async function mockLanguage(page: Page, initial: Language, anonymous = false) {
    const account = await mockApi(page, {
        account: {
            current: anonymous
                ? null
                : accountWith({ language_preference: initial }),
        },
    });
    let language = initial;
    const session = () => ({ ...sessionIdentity(account.current), language });
    await page.route("**/api/session/", (route) =>
        route.fulfill({ json: session() }),
    );
    await page.route("**/api/session/language/", async (route) => {
        expect(route.request().method()).toBe("POST");
        expect(route.request().headers()["x-csrftoken"]).toBe(
            session().csrf_token,
        );
        language = route.request().postDataJSON().language as Language;
        if (account.current)
            account.current = accountWith({ language_preference: language });
        await route.fulfill({
            json: session(),
            headers: {
                "Set-Cookie": `pyracast_language=${language}; Path=/; HttpOnly; SameSite=Lax; Max-Age=31536000`,
            },
        });
    });
    return account;
}

test("a Turkish signup link applies guest language before showing the form and keeps a later choice", async ({
    page,
    baseURL,
}) => {
    await page
        .context()
        .addCookies([
            { name: "pyracast_language", value: "en", url: baseURL! },
        ]);
    await mockLanguage(page, "en", true);
    let release!: () => void;
    const pending = new Promise<void>((resolve) => {
        release = resolve;
    });
    await page.route("**/api/session/language/", async (route) => {
        await pending;
        await route.fallback();
    });
    const requested = page.waitForRequest("**/api/session/language/");
    await page.goto("/app/?signup=1&language=tr");
    await requested;
    await expect(
        page.getByRole("heading", { name: "Create account" }),
    ).toHaveCount(0);
    await expect(page.getByLabel("Email", { exact: true })).toHaveCount(0);
    release();
    await expect(
        page.getByRole("heading", { name: "Hesap oluştur" }),
    ).toBeVisible();
    await expect(page).toHaveURL("/app/?signup=1");
    await page.getByLabel("Dil", { exact: true }).selectOption("en");
    await expect(
        page.getByRole("heading", { name: "Create account" }),
    ).toBeVisible();
    await page.reload();
    await expect(
        page.getByRole("heading", { name: "Create account" }),
    ).toBeVisible();
});

test("public language never replaces a signed in account preference", async ({
    page,
}) => {
    await mockLanguage(page, "en");
    let writes = 0;
    await page.route("**/api/session/language/", async (route) => {
        writes += 1;
        await route.fallback();
    });
    await page.goto("/app/?language=tr");
    await expect(
        page.getByRole("heading", { name: "Plants", exact: true }),
    ).toBeVisible();
    await expect(page.locator("html")).toHaveAttribute("lang", "en");
    await expect(page).toHaveURL("/app/w/1/");
    expect(writes).toBe(0);
});

test("matching guest language does not write another preference", async ({
    page,
}) => {
    await mockLanguage(page, "tr", true);
    let writes = 0;
    await page.route("**/api/session/language/", async (route) => {
        writes += 1;
        await route.fallback();
    });
    await page.goto("/app/?language=tr");
    await expect(
        page.getByRole("heading", { name: "Tekrar hoş geldiniz" }),
    ).toBeVisible();
    await expect(page).toHaveURL("/app/");
    expect(writes).toBe(0);
});

for (const outcome of ["success", "failure"] as const) {
    test(`an obsolete public language ${outcome} cannot replace a newer selection`, async ({
        page,
    }) => {
        const account = await mockLanguage(page, "en", true);
        let release!: () => void;
        const pending = new Promise<void>((resolve) => {
            release = resolve;
        });
        await page.route("**/api/session/language/", async (route) => {
            await pending;
            await route.fulfill(
                outcome === "success"
                    ? {
                          json: {
                              ...sessionIdentity(account.current),
                              language: "tr",
                          },
                      }
                    : { status: 503, body: "unavailable" },
            );
        });
        const requested = page.waitForRequest("**/api/session/language/");
        await page.goto("/app/?language=tr&signup=1");
        await requested;
        await page.evaluate(() =>
            window.history.replaceState(null, "", "/app/?language=en&signup=1"),
        );
        await expect(
            page.getByRole("heading", { name: "Create account" }),
        ).toBeVisible();
        const finished = page.waitForResponse("**/api/session/language/");
        release();
        await finished;
        await expect(
            page.getByRole("heading", { name: "Create account" }),
        ).toBeVisible();
        await expect(page.getByRole("main").getByRole("alert")).toHaveCount(0);
        await expect(page).toHaveURL("/app/?signup=1");
    });
}

test("failed public language selection offers a retry in the session language before exposing authentication", async ({
    page,
}) => {
    await mockLanguage(page, "en", true);
    let attempts = 0;
    await page.route("**/api/session/language/", async (route) => {
        if (++attempts === 1)
            await route.fulfill({ status: 503, body: "unavailable" });
        else await route.fallback();
    });
    await page.goto("/app/?language=tr&signup=1");
    await expect(page.getByRole("main").getByRole("alert")).toHaveText(
        "The language could not be saved. Try again.",
    );
    await expect(page.locator("html")).toHaveAttribute("lang", "en");
    await expect(page.getByLabel("Email", { exact: true })).toHaveCount(0);
    await page.getByRole("button", { name: "Try again" }).click();
    await expect(
        page.getByRole("heading", { name: "Hesap oluştur" }),
    ).toBeVisible();
    expect(attempts).toBe(2);
});

test("focus reads wait while the language hand-off is pending or failed", async ({
    page,
}) => {
    await mockLanguage(page, "en", true);
    let reads = 0;
    await page.route("**/api/session/", async (route) => {
        reads += 1;
        await route.fallback();
    });
    let attempts = 0;
    let release!: () => void;
    const held = new Promise<void>((resolve) => (release = resolve));
    await page.route("**/api/session/language/", async (route) => {
        if (++attempts > 1) return route.fallback();
        await held;
        await route.fulfill({ status: 503, body: "unavailable" });
    });
    const requested = page.waitForRequest("**/api/session/language/");
    await page.goto("/app/?language=tr&signup=1");
    await requested;
    const initial = reads;
    const focus = () =>
        page.evaluate(() => window.dispatchEvent(new Event("focus")));
    await focus();
    release();
    await expect(page.getByRole("main").getByRole("alert")).toHaveText(
        "The language could not be saved. Try again.",
    );
    await focus();
    await page.getByRole("button", { name: "Try again" }).click();
    await expect(
        page.getByRole("heading", { name: "Hesap oluştur" }),
    ).toBeVisible();
    expect(attempts).toBe(2);
    expect(reads).toBe(initial);
});

test("a resolved account language overrides the browser and stale cookie without flashing another workspace", async ({
    page,
    baseURL,
}) => {
    await page
        .context()
        .addCookies([
            { name: "pyracast_language", value: "en", url: baseURL! },
        ]);
    await mockLanguage(page, "tr");
    await page.addInitScript(() => {
        const headings: string[] = [];
        Object.assign(window, { seenHeadings: headings });
        new MutationObserver(() => {
            for (const heading of document.querySelectorAll("h1"))
                headings.push(heading.textContent ?? "");
        }).observe(document, { childList: true, subtree: true });
    });
    await page.goto("/app/");
    await expect(
        page.getByRole("heading", { name: "Santraller" }),
    ).toBeVisible();
    await expect(page.locator("html")).toHaveAttribute("lang", "tr");
    const headings = await page.evaluate(
        () => (window as unknown as { seenHeadings: string[] }).seenHeadings,
    );
    expect(headings).not.toContain("Plants");
    await page.getByRole("button", { name: "Hesap", exact: true }).click();
    await expect(page.getByLabel("Dil", { exact: true })).toHaveValue("tr");
    await expect(
        page.getByRole("heading", { name: "İki adımlı doğrulama" }),
    ).toBeVisible();
});

test("guest selection persists on reload and preserves the form while switching", async ({
    page,
}) => {
    await mockLanguage(page, "en", true);
    await page.goto("/app/");
    await page.getByLabel("Email", { exact: true }).fill("owner@example.test");
    await page.getByLabel("Language", { exact: true }).selectOption("tr");
    await expect(
        page.getByRole("heading", { name: "Tekrar hoş geldiniz" }),
    ).toBeVisible();
    await expect(page.getByLabel("E-posta", { exact: true })).toHaveValue(
        "owner@example.test",
    );
    await expect(
        page.getByRole("link", { name: "Ana sayfa", exact: true }),
    ).toHaveAttribute("href", "/tr/");
    await expect(
        page.getByRole("link", { name: "Gizlilik", exact: true }),
    ).toHaveAttribute("href", "/tr/privacy/");
    await expect(
        page.getByRole("link", { name: "Kullanım koşulları", exact: true }),
    ).toHaveAttribute("href", "/tr/terms/");
    await expect(
        page.getByRole("link", { name: "Veri işleme", exact: true }),
    ).toHaveAttribute("href", "/tr/data-processing/");
    await expect(
        page.getByRole("link", { name: "İletişim", exact: true }),
    ).toHaveAttribute("href", "/tr/iletisim/");
    await page.reload();
    await expect(
        page.getByRole("heading", { name: "Tekrar hoş geldiniz" }),
    ).toBeVisible();
    const cookie = (await page.context().cookies()).find(
        (item) => item.name === "pyracast_language",
    );
    expect(cookie).toMatchObject({
        value: "tr",
        httpOnly: true,
        sameSite: "Lax",
    });
    await page.getByLabel("Dil", { exact: true }).selectOption("en");
    await expect(
        page.getByRole("heading", { name: "Welcome back" }),
    ).toBeVisible();
    await expect(
        page.getByRole("link", { name: "Homepage", exact: true }),
    ).toHaveAttribute("href", "/");
    await expect(
        page.getByRole("link", { name: "Privacy", exact: true }),
    ).toHaveAttribute("href", "/privacy/");
    await expect(
        page.getByRole("link", { name: "Data processing", exact: true }),
    ).toHaveAttribute("href", "/data-processing/");
    await expect(
        page.getByRole("link", { name: "Contact", exact: true }),
    ).toHaveAttribute("href", "/contact/");
});

test("a failed save keeps the current language and offers an accessible error", async ({
    page,
}) => {
    await mockLanguage(page, "en", true);
    await page.route("**/api/session/language/", (route) =>
        route.fulfill({ status: 503, body: "unavailable" }),
    );
    await page.goto("/app/");
    await page.getByLabel("Language", { exact: true }).selectOption("tr");
    await expect(page.getByRole("main").getByRole("alert")).toHaveText(
        "The language could not be saved. Try again.",
    );
    await expect(page.getByLabel("Language", { exact: true })).toHaveValue(
        "en",
    );
    await expect(page.getByLabel("Language", { exact: true })).toBeEnabled();
    await expect(page.locator("html")).toHaveAttribute("lang", "en");
});

test("a language save whose answer was lost says its outcome is not known", async ({
    page,
}) => {
    await mockLanguage(page, "en", true);
    await page.route("**/api/session/language/", (route) =>
        route.fulfill({ status: 502, body: "lost" }),
    );
    await page.goto("/app/");
    await page.getByLabel("Language", { exact: true }).selectOption("tr");
    await expect(page.getByRole("main").getByRole("alert")).toHaveText(
        "It is not known whether it was saved. Check before you send it again.",
    );
    await expect(page.getByLabel("Language", { exact: true })).toHaveValue(
        "en",
    );
});

test("Turkish mobile navigation remains accessible without horizontal overflow", async ({
    page,
}, testInfo) => {
    await page.setViewportSize({ width: 360, height: 800 });
    await mockLanguage(page, "tr");
    await page.goto("/app/");
    await expect(
        page.getByRole("heading", { name: "Santraller" }),
    ).toBeVisible();
    await expect(
        page.getByRole("combobox", { name: "Çalışma alanı" }),
    ).toBeVisible();
    const selector = await page
        .getByRole("combobox", { name: "Çalışma alanı" })
        .boundingBox();
    const signOut = await page
        .getByRole("button", { name: "Çıkış yap", exact: true })
        .boundingBox();
    expect(selector).not.toBeNull();
    expect(signOut).not.toBeNull();
    expect(selector!.x + selector!.width).toBeLessThanOrEqual(signOut!.x);
    expect(
        await page.evaluate(
            () => document.documentElement.scrollWidth <= window.innerWidth,
        ),
    ).toBe(true);
    expect(await accessibilityViolations(page)).toEqual([]);
    await page.screenshot({
        path: testInfo.outputPath("turkish-mobile.png"),
        fullPage: true,
    });
    await page.getByRole("link", { name: /East array/ }).click();
    await expect(
        page.getByRole("button", { name: "Tahmin", exact: true }),
    ).toBeVisible();
    const main = page.getByRole("main");
    await expect(main.getByText(/© 2024-6 Google LLC/)).toBeVisible();
    await expect(
        main.getByRole("link", { name: "Veri kaynakları" }),
    ).toHaveAttribute("href", "/tr/veri-kaynaklari/");
    await page.screenshot({
        path: testInfo.outputPath("turkish-plant-mobile.png"),
        fullPage: true,
    });
    expect(
        await page.evaluate(
            () => document.documentElement.scrollWidth <= window.innerWidth,
        ),
    ).toBe(true);
});

function flatten(input: object, prefix = ""): Record<string, string> {
    return Object.fromEntries(
        Object.entries(input).flatMap(([key, value]) => {
            const name = prefix ? `${prefix}.${key}` : key;
            return typeof value === "string"
                ? [[name, value]]
                : Object.entries(flatten(value, name));
        }),
    );
}

function argumentsIn(elements: MessageFormatElement[]): string[] {
    return [
        ...new Set(
            elements.flatMap((element): string[] => {
                if (
                    element.type === TYPE.literal ||
                    element.type === TYPE.pound
                )
                    return [];
                const argument =
                    element.type === TYPE.tag
                        ? `tag:${element.value}`
                        : element.value;
                if (
                    element.type === TYPE.select ||
                    element.type === TYPE.plural
                )
                    return [
                        argument,
                        ...Object.values(element.options).flatMap((option) =>
                            argumentsIn(option.value),
                        ),
                    ];
                return element.type === TYPE.tag
                    ? [argument, ...argumentsIn(element.children)]
                    : [argument];
            }),
        ),
    ].sort();
}

test("all translated messages are valid ICU and preserve keys and interpolation contracts", () => {
    const english = flatten(messages.en);
    const turkish = flatten(messages.tr);
    expect(Object.keys(turkish).sort()).toEqual(Object.keys(english).sort());
    for (const [key, value] of Object.entries(english)) {
        const translated = turkish[key];
        expect(typeof translated, key).toBe("string");
        expect(translated?.trim(), key).not.toBe("");
        expect(argumentsIn(parse(translated ?? "")), key).toEqual(
            argumentsIn(parse(value)),
        );
    }
});

test("a count in a sentence is grouped as the language groups numbers", () => {
    const count = { count: 1284 };
    const sentences: [
        string,
        Record<string, number | string>,
        string,
        string,
    ][] = [
        [
            "Dashboard.shownOf",
            { shown: 1284, total: 2391 },
            "1,284 of 2,391 plants shown",
            "2.391 santralden 1.284 tanesi gösteriliyor",
        ],
        [
            "Security.recoveryCount",
            { unused: 1284, total: 2391 },
            "1,284 of 2,391 recovery codes unused.",
            "2.391 kurtarma kodundan 1.284 tanesi kullanılmamış.",
        ],
        [
            "ForecastPerformance.daily_page",
            { first: 1, last: 30, total: 1284 },
            "Days 1–30 of 1,284",
            "1.284 günün 1–30 arası",
        ],
        [
            "ProductionHistory.missing_intervals",
            count,
            "1,284 values missing",
            "1.284 değer eksik",
        ],
        [
            "ProductionImport.success.written",
            { written: 1284 },
            "Uploaded 1,284 values",
            "1.284 değer yüklendi",
        ],
        [
            "ProductionImport.success.unchanged",
            { unchanged: 2391 },
            "2,391 unchanged",
            "2.391 değişmedi",
        ],
        ["ProductionImport.rows", count, "1,284 values", "1.284 değer"],
        [
            "WorkspaceMembers.reminderLimitWarning",
            count,
            "The forecast email of 1,284 plants is at its recipient limit. Adding a member stops it.",
            "1.284 santralin tahmin e-postası alıcı sınırında. Yeni üye eklerseniz bu e-posta durur.",
        ],
        [
            "ChangeRequests.pendingContext",
            count,
            "You have 1,284 requests awaiting approval",
            "Onay bekleyen 1.284 talebiniz var",
        ],
    ];
    const translators = {
        en: createTranslator({ locale: "en", messages: messages.en }),
        tr: createTranslator({ locale: "tr", messages: messages.tr }),
    };
    for (const [key, values, english, turkish] of sentences) {
        expect(translators.en(key as never, values as never), key).toBe(
            english,
        );
        expect(translators.tr(key as never, values as never), key).toBe(
            turkish,
        );
    }
});

test("Turkish plant search and capacity formatting follow the selected language", async ({
    page,
}) => {
    await mockLanguage(page, "tr");
    await page.route("**/api/tenants/1/sites/", (route) =>
        route.fulfill({
            json: paged([
                {
                    ...region,
                    plant: {
                        ...plant,
                        name: "IŞIK GES",
                        capacity: {
                            ...plant.capacity,
                            rows: [
                                {
                                    ...plant.capacity.rows[0],
                                    dc_capacity_mw: 1234.5,
                                },
                            ],
                        },
                    },
                },
                ...Array.from({ length: 8 }, (_, index) => ({
                    ...region,
                    id: 30 + index,
                    name: `Güney ${index + 1}`,
                    plant: {
                        ...plant,
                        id: 40 + index,
                        name: `Güney ${index + 1}`,
                    },
                })),
            ]),
        }),
    );
    await page.goto("/app/");
    await page.getByRole("searchbox", { name: "Santral ara" }).fill("ışık");
    await expect(page.getByRole("link", { name: /IŞIK GES/ })).toBeVisible();
    await expect(page.getByText("1.234,5 MWp", { exact: true })).toBeVisible();
});

test("coded forecast errors are explained in the selected language", async ({
    page,
}) => {
    await mockLanguage(page, "tr");
    await page.route("**/plants/21/forecast/**", async (route) => {
        const cookie = (await route.request().headerValue("cookie")) ?? "";
        await route.fulfill({
            status: 400,
            json: errorBody(
                "date_out_of_range",
                cookie.includes("pyracast_language=en")
                    ? "The selected data is not available for this date. Choose another date."
                    : "Seçilen veri bu tarih için yok. Başka bir tarih seçin.",
            ),
        });
    });
    await page.goto("/app/");
    await page.getByRole("link", { name: /East array/ }).click();
    const failure = page.getByRole("main").getByRole("alert");
    await expect(failure.locator("p")).toHaveText(
        "Seçilen veri bu tarih için yok. Başka bir tarih seçin.",
    );
    await expect(failure.getByRole("button")).toHaveText("Tekrar dene");
    await page.getByRole("button", { name: "Hesap", exact: true }).click();
    await page.getByLabel("Dil", { exact: true }).selectOption("en");
    await expect(
        page.getByRole("heading", { name: "Account", exact: true }),
    ).toBeVisible();
    await page.getByRole("button", { name: /Plants/ }).click();
    await page.getByRole("link", { name: /East array/ }).click();
    await expect(failure.locator("p")).toHaveText(
        "The selected data is not available for this date. Choose another date.",
    );
    await expect(failure.getByRole("button")).toHaveText("Try again");
});

test.describe("the session end notice", () => {
    test.use({ timezoneId: "Europe/Istanbul" });
    for (const [language, heading, notice] of [
        ["en", "Plants", "Automatic sign-out at 22:00. Save your work."],
        [
            "tr",
            "Santraller",
            "Otomatik çıkış saati: 22:00. Çalışmanızı kaydedin.",
        ],
    ] as const) {
        test(`appears five minutes before the session ends in ${language}`, async ({
            page,
        }) => {
            await page.clock.install({
                time: new Date("2026-11-18T18:54:00Z"),
            });
            const account = await mockLanguage(page, language);
            await page.route("**/api/session/", (route) =>
                route.fulfill({
                    json: {
                        ...sessionIdentity(account.current),
                        language,
                        expires_at: "2026-11-18T19:00:00Z",
                    },
                }),
            );
            await page.goto("/app/");
            await expect(
                page.getByRole("heading", { name: heading, exact: true }),
            ).toBeVisible();
            await expect(page.getByText(notice)).toHaveCount(0);
            await page.clock.runFor(60_000);
            await expect(page.getByText(notice)).toBeVisible();
        });
    }
});

test("the signed-in app footer links legal pages in the active language", async ({
    page,
}) => {
    for (const [language, links] of [
        [
            "en",
            [
                ["Terms", "/terms/"],
                ["Privacy", "/privacy/"],
                ["Data processing", "/data-processing/"],
                ["Data sources", "/data-sources/"],
                ["Contact", "/contact/"],
            ],
        ],
        [
            "tr",
            [
                ["Kullanım koşulları", "/tr/terms/"],
                ["Gizlilik", "/tr/privacy/"],
                ["Veri işleme", "/tr/data-processing/"],
                ["Veri kaynakları", "/tr/veri-kaynaklari/"],
                ["İletişim", "/tr/iletisim/"],
            ],
        ],
    ] as const) {
        await mockLanguage(page, language);
        await page.goto("/app/");
        const footer = page.locator("footer.app-footer");
        for (const [name, href] of links) {
            await expect(
                footer.getByRole("link", { name, exact: true }),
            ).toHaveAttribute("href", href);
        }
        const name = language === "en" ? "Data sources" : "Veri kaynakları";
        const credits = page.locator("main").getByText(/© 2024-6 Google LLC/);
        await expect(credits).toBeVisible();
        await expect(
            page
                .locator("main")
                .getByRole("link", { name: "Weather data by Open-Meteo.com" }),
        ).toHaveAttribute("href", "https://open-meteo.com/");
        await footer.getByRole("link", { name, exact: true }).click();
        await expect(
            page.getByRole("heading", { name, level: 1 }),
        ).toBeVisible();
    }
});

import { legalCopy } from "../src/features/public-site/legal-copy";
import { expect, test } from "./support/test";

const VALID_EIC = "40W000000013383H";

test("home and contact each link once to the localized proof request page, and sitemap excludes it", async ({
    page,
    request,
}) => {
    const sitemap = await request.get("/sitemap.xml");
    expect(sitemap.status()).toBe(200);
    const xml = await sitemap.text();
    expect(xml).not.toContain("/proof-request/");
    expect(xml).not.toContain("/tr/proof-request/");

    for (const [route, expectedHref] of [
        ["/", "/proof-request/"],
        ["/tr/", "/tr/proof-request/"],
        ["/contact/", "/proof-request/"],
        ["/tr/iletisim/", "/tr/proof-request/"],
    ] as const) {
        await page.goto(route);
        const links = page.locator(`main a[href="${expectedHref}"]`);
        await expect(links, route).toHaveCount(1);
        await expect(links.first(), route).toBeVisible();
    }
});

test("proof request stays outside AppRoot, switches language cleanly, and explains earliest review without promising delivery", async ({
    page,
}) => {
    const sessionCalls: string[] = [];
    await page.route("**/api/session/", (route) => {
        sessionCalls.push(route.request().url());
        return route.abort();
    });

    await page.goto("/proof-request/");
    await expect(page.locator("html")).toHaveAttribute("lang", "en");
    await expect(page.locator("main header")).toContainText(
        "We compare our day-ahead forecast and your first generation schedule (KGÜP) published on EPİAŞ with your actual production, on one page.",
    );
    await expect(page.locator("main header")).toContainText(
        "The first comparisons cover January 2027 and are prepared once settlement is final, on 16 February 2027 at the earliest.",
    );
    await expect(page.locator("main header")).not.toContainText("authority");
    await expect(page.locator("main")).toContainText(
        "The comparison report is prepared in Turkish.",
    );
    expect(sessionCalls).toEqual([]);

    const switchLink = page
        .locator("header")
        .getByRole("link", { name: "Türkçe" })
        .first();
    await expect(switchLink).toHaveAttribute(
        "href",
        "/tr/proof-request/?language=tr",
    );
    await switchLink.click();
    await expect(page).toHaveURL(/\/tr\/proof-request\/$/);
    await expect(page.locator("html")).toHaveAttribute("lang", "tr");
    await expect(page.locator("main header")).toContainText(
        "Gün öncesi tahminimizi ve EPİAŞ'ta yayımlanan ilk KGÜP'ünüzü, gerçekleşen üretiminizle tek sayfada karşılaştırırız.",
    );
    await expect(page.locator("main header")).toContainText(
        "İlk karşılaştırmalar Ocak 2027 içindir ve uzlaştırma kesinleşince, en erken 16 Şubat 2027'de hazırlanır.",
    );
    await expect(page.locator("main header")).not.toContainText("yetkiniz");

    sessionCalls.length = 0;
    await page.goto("/tr/proof-request/");
    await expect(page.locator("main")).toContainText("16 Şubat 2027");
    expect(sessionCalls).toEqual([]);
});

test("pre-hydration form uses POST so inputs never leak into URLs", async ({
    browser,
    baseURL,
}) => {
    const context = await browser.newContext({
        baseURL,
        javaScriptEnabled: false,
    });
    try {
        const page = await context.newPage();
        await page.goto("/tr/proof-request/");
        const form = page.locator("main form");
        await expect(form).toHaveAttribute("method", "post");
        await expect(
            form.getByRole("button", { name: "Karşılaştırma iste" }),
        ).toBeDisabled();
        expect(page.url()).not.toContain("?");
    } finally {
        await context.close();
    }
});

test("form keeps edits across mode switches and privacy notice tab, guards double submit, and sends exact schema fields", async ({
    page,
}) => {
    const calls: {
        body: Record<string, unknown>;
        headers: Record<string, string>;
    }[] = [];
    let releaseFirst: () => void = () => {};
    await page.route("**/api/proof-requests/", async (route) => {
        const req = route.request();
        calls.push({
            body: req.postDataJSON() as Record<string, unknown>,
            headers: req.headers(),
        });
        await new Promise<void>((resolve) => {
            releaseFirst = resolve;
        });
        await route.fulfill({
            status: 202,
            contentType: "application/json",
            json: {
                status: "received",
                message:
                    "Önce santral adına yetkinizi ve uzlaştırma verisini kontrol ederiz. Karşılaştırma hazırlanırsa bağlantısını iş e-postanıza göndeririz.",
            },
        });
    });

    await page.goto("/tr/proof-request/");
    await page.getByLabel("Santral adı").fill("Örnek Güneş GES");
    await page.getByRole("textbox", { name: "İl" }).fill("Konya");
    await page.getByRole("radio", { name: "Piyasa kodu (EIC)" }).check();
    await page
        .getByRole("textbox", { name: "Piyasa kodu (EIC)" })
        .fill(VALID_EIC);
    await page.getByRole("radio", { name: "İl" }).check();
    await expect(page.getByRole("textbox", { name: "İl" })).toHaveValue(
        "Konya",
    );
    await page.getByRole("radio", { name: "Piyasa kodu (EIC)" }).check();
    await expect(
        page.getByRole("textbox", { name: "Piyasa kodu (EIC)" }),
    ).toHaveValue(VALID_EIC);

    await page.getByLabel("İş e-postası").fill("muhendis@firma.example");
    await page
        .getByLabel("Santraldeki göreviniz")
        .selectOption("operations_engineer");

    const noticeLink = page.getByRole("link", { name: /Aydınlatma metnini/ });
    await expect(noticeLink).toHaveAttribute("href", "/tr/privacy/");
    await expect(noticeLink).toHaveAttribute("target", "_blank");
    await expect(noticeLink).toHaveAttribute("rel", "noopener noreferrer");
    await expect(noticeLink).toHaveAccessibleName(
        "Aydınlatma metnini (yeni sekmede açılır)",
    );
    const hintBox = await noticeLink.locator("span").boundingBox();
    expect(hintBox?.width).toBeLessThanOrEqual(1);
    expect(hintBox?.height).toBeLessThanOrEqual(1);

    const checkbox = page.getByRole("checkbox");
    await expect(checkbox).not.toBeChecked();
    await checkbox.check();

    const submit = page.getByRole("button", { name: "Karşılaştırma iste" });
    await expect(submit).toBeEnabled();
    await submit.evaluate((button: HTMLButtonElement) => {
        button.click();
        button.click();
    });

    await expect.poll(() => calls.length).toBe(1);
    // All editable controls are locked while submission is in flight
    await expect(page.getByLabel("Santral adı")).toBeDisabled();
    await expect(page.getByRole("radio", { name: "İl" })).toBeDisabled();
    await expect(
        page.getByRole("textbox", { name: "Piyasa kodu (EIC)" }),
    ).toBeDisabled();
    await expect(page.getByLabel("İş e-postası")).toBeDisabled();
    await expect(page.getByLabel("Santraldeki göreviniz")).toBeDisabled();
    await expect(page.getByRole("checkbox")).toBeDisabled();
    releaseFirst();

    await expect(
        page.getByRole("heading", { name: "Talebiniz alındı" }),
    ).toBeVisible();
    await expect(page.locator("main")).toContainText(
        "Önce santral adına yetkinizi ve uzlaştırma verisini kontrol ederiz. Karşılaştırma hazırlanırsa bağlantısını iş e-postanıza göndeririz.",
    );

    expect(calls).toHaveLength(1);
    expect(calls[0]!.headers["accept-language"]).toBe("tr");
    expect(calls[0]!.headers["cookie"]).toBeUndefined();
    expect(calls[0]!.body).toEqual({
        plant_name: "Örnek Güneş GES",
        plant_eic: VALID_EIC,
        province: "",
        email: "muhendis@firma.example",
        role: "operations_engineer",
        language: "tr",
        kvkk_acknowledged: true,
        kvkk_notice_version: legalCopy("tr", "privacy").updated,
    });
    expect(calls[0]!.body).not.toHaveProperty("company_name");
    expect(calls[0]!.body).not.toHaveProperty("capacity_mw");
});

test("form handles client errors, server 400/stale/403/429/503/malformed/network failures and keeps all edits for manual retry", async ({
    page,
}) => {
    await page.goto("/proof-request/");

    // Client-side validation focuses first error
    await page.getByRole("button", { name: "Request comparison" }).click();
    await expect(page.getByLabel("Plant name")).toBeFocused();
    await expect(page.getByLabel("Plant name")).toHaveAttribute(
        "aria-invalid",
        "true",
    );

    // Client-side validation in EIC mode: empty EIC, then invalid EIC
    await page.getByLabel("Plant name").fill("Solar Example Plant");
    await page.getByRole("radio", { name: "Market code (EIC)" }).check();
    await page.getByRole("button", { name: "Request comparison" }).click();
    await expect(
        page.getByRole("textbox", { name: "Market code (EIC)" }),
    ).toBeFocused();
    await expect(page.locator("#proof-eic-error")).toContainText(
        /Enter the 16-character market code \(EIC\)/i,
    );
    await page
        .getByRole("textbox", { name: "Market code (EIC)" })
        .fill("40W000000013383A");
    await page.getByRole("button", { name: "Request comparison" }).click();
    await expect(page.locator("#proof-eic-error")).toContainText(
        /check character/i,
    );
    await page
        .getByRole("textbox", { name: "Market code (EIC)" })
        .fill(VALID_EIC);
    await page.getByLabel("Work email").fill("ops@plant.example");
    await page
        .getByLabel("Your role for this plant")
        .selectOption("aggregator");
    await page.getByRole("checkbox").check();

    // Server 400 pointing to province while in EIC mode switches back to province
    await page.route("**/api/proof-requests/", (route) =>
        route.fulfill({
            status: 400,
            contentType: "application/json",
            json: {
                code: "invalid_request",
                message: "Check the highlighted fields.",
                fields: { province: "Enter the plant province." },
            },
        }),
    );
    await page.getByRole("button", { name: "Request comparison" }).click();
    await expect(page.getByRole("textbox", { name: "Province" })).toBeVisible();
    await expect(page.locator("#proof-province-error")).toContainText(
        /Enter the plant province/i,
    );
    await page.getByRole("textbox", { name: "Province" }).fill("Ankara");

    const scenarios: {
        label: string;
        handler: Parameters<typeof page.route>[1];
        expectedText: RegExp;
    }[] = [
        {
            label: "400 field error",
            handler: (route) =>
                route.fulfill({
                    status: 400,
                    contentType: "application/json",
                    json: {
                        code: "invalid_request",
                        message: "Check the highlighted fields.",
                        fields: { email: "Use a plain email address." },
                    },
                }),
            expectedText: /Use a plain email address\./,
        },
        {
            label: "400 stale notice",
            handler: (route) =>
                route.fulfill({
                    status: 400,
                    contentType: "application/json",
                    json: {
                        code: "invalid_request",
                        message: "Check the privacy notice date.",
                        fields: {
                            kvkk_notice_version:
                                "Check the privacy notice date.",
                        },
                    },
                }),
            expectedText: /privacy notice has been updated/i,
        },
        {
            label: "400 generic server message without fields",
            handler: (route) =>
                route.fulfill({
                    status: 400,
                    contentType: "application/json",
                    json: {
                        code: "invalid_request",
                        message: "Request body could not be accepted.",
                    },
                }),
            expectedText: /Request body could not be accepted\./,
        },
        {
            label: "403 forbidden",
            handler: (route) =>
                route.fulfill({
                    status: 403,
                    contentType: "application/json",
                    json: { code: "csrf_failed", message: "Forbidden" },
                }),
            expectedText:
                /The request was not accepted\. Your entries are still here, try sending it again\./,
        },
        {
            label: "429 throttled with seconds body",
            handler: (route) =>
                route.fulfill({
                    status: 429,
                    contentType: "application/json",
                    json: {
                        code: "throttled",
                        message: "Too many requests",
                        retry_after: 45,
                    },
                }),
            expectedText: /45 seconds/i,
        },
        {
            label: "429 throttled with Retry-After minutes body",
            handler: (route) =>
                route.fulfill({
                    status: 429,
                    headers: { "Retry-After": "120" },
                    contentType: "application/json",
                    json: {
                        code: "throttled",
                        message: "Too many requests",
                        retry_after: 120,
                    },
                }),
            expectedText: /2 minutes/i,
        },
        {
            label: "429 throttled with integer Retry-After header hours",
            handler: (route) =>
                route.fulfill({
                    status: 429,
                    headers: { "Retry-After": "7200" },
                    contentType: "application/json",
                    json: { code: "throttled", message: "Too many requests" },
                }),
            expectedText: /2 hours/i,
        },
        {
            label: "429 throttled with HTTP-date Retry-After header",
            handler: async (route) => {
                const retryAt = await page.evaluate(() =>
                    new Date(Date.now() + 90_000).toUTCString(),
                );
                await route.fulfill({
                    status: 429,
                    headers: { "Retry-After": retryAt },
                    contentType: "application/json",
                    json: { code: "throttled", message: "Too many requests" },
                });
            },
            expectedText: /2 minutes/i,
        },
        {
            label: "429 throttled without retry_after",
            handler: (route) =>
                route.fulfill({
                    status: 429,
                    headers: { "Retry-After": "not-a-date" },
                    contentType: "application/json",
                    json: { code: "throttled", message: "Too many requests" },
                }),
            expectedText: /Wait a moment and try again/i,
        },
        {
            label: "503 busy",
            handler: (route) =>
                route.fulfill({
                    status: 503,
                    contentType: "application/json",
                    json: { code: "busy", message: "Busy" },
                }),
            expectedText: /server could not process/i,
        },
        {
            label: "unexpected 404 status",
            handler: (route) =>
                route.fulfill({
                    status: 404,
                    contentType: "application/json",
                    json: { code: "not_found", message: "Not found" },
                }),
            expectedText: /unexpected reply/i,
        },
        {
            label: "malformed 202 reply",
            handler: (route) =>
                route.fulfill({
                    status: 202,
                    contentType: "text/plain",
                    body: "not-json",
                }),
            expectedText: /unexpected reply/i,
        },
        {
            label: "network failure",
            handler: (route) => route.abort("internetdisconnected"),
            expectedText: /Could not reach the server/i,
        },
    ];

    for (const scenario of scenarios) {
        await page.unroute("**/api/proof-requests/");
        await page.route("**/api/proof-requests/", scenario.handler);
        await page.getByRole("button", { name: "Request comparison" }).click();
        await expect(page.locator("main"), scenario.label).toContainText(
            scenario.expectedText,
        );
        // Edits remain in memory
        await expect(page.getByLabel("Plant name")).toHaveValue(
            "Solar Example Plant",
        );
        await expect(
            page.getByRole("textbox", { name: "Province" }),
        ).toHaveValue("Ankara");
        await expect(page.getByLabel("Work email")).toHaveValue(
            "ops@plant.example",
        );
        await expect(page.getByRole("checkbox")).toBeChecked();
    }

    // Offline browser check keeps edits before any network call
    await page.context().setOffline(true);
    await page.getByRole("button", { name: "Request comparison" }).click();
    await expect(page.locator("main")).toContainText(
        /Could not reach the server/i,
    );
    await page.context().setOffline(false);

    // Manual retry succeeds after all errors
    await page.unroute("**/api/proof-requests/");
    await page.route("**/api/proof-requests/", (route) =>
        route.fulfill({
            status: 202,
            contentType: "application/json",
            json: {
                status: "received",
                message:
                    "We first check your authority for the plant and its settled data. If a comparison is prepared, we send its link to your work email.",
            },
        }),
    );
    await page.getByRole("button", { name: "Request comparison" }).click();
    await expect(
        page.getByRole("heading", { name: "Request received" }),
    ).toBeVisible();
});

test("stale notice recovery loads the updated notice version without wiping edits and requires re-acknowledgement", async ({
    page,
}) => {
    const submittedVersions: string[] = [];
    await page.route("**/api/proof-requests/", (route) => {
        const body = route.request().postDataJSON() as {
            kvkk_notice_version?: string;
        };
        submittedVersions.push(String(body.kvkk_notice_version ?? ""));
        if (submittedVersions.length === 1) {
            return route.fulfill({
                status: 400,
                contentType: "application/json",
                json: {
                    code: "invalid_request",
                    message: "Check the privacy notice date.",
                    fields: {
                        kvkk_notice_version: "Check the privacy notice date.",
                    },
                },
            });
        }
        return route.fulfill({
            status: 202,
            contentType: "application/json",
            json: {
                status: "received",
                message:
                    "We first check your authority for the plant and its settled data. If a comparison is prepared, we send its link to your work email.",
            },
        });
    });

    await page.goto("/proof-request/");
    await page.getByLabel("Plant name").fill("Keep Edits Solar GES");
    await page.getByRole("textbox", { name: "Province" }).fill("Izmir");
    await page.getByLabel("Work email").fill("ops@keep.example");
    await page
        .getByLabel("Your role for this plant")
        .selectOption("plant_owner");
    await page.getByRole("checkbox").check();

    // First notice refresh fails (network error), keeping edits and offering retry; second succeeds
    let refreshAttempts = 0;
    await page.route("**/proof-request/", async (route) => {
        refreshAttempts += 1;
        if (refreshAttempts === 1) {
            await route.abort("failed");
            return;
        }
        const response = await route.fetch();
        const html = (await response.text()).replaceAll(
            legalCopy("en", "privacy").updated,
            "2027-01-05",
        );
        await route.fulfill({ response, body: html });
    });

    await page.getByRole("button", { name: "Request comparison" }).click();
    await expect(page.locator("main")).toContainText(
        /privacy notice has been updated/i,
    );
    const loadCurrent = page.getByRole("button", {
        name: "Load current privacy notice",
    });
    await expect(loadCurrent).toBeVisible();
    await loadCurrent.click();
    await expect(page.locator("main")).toContainText(
        /Could not load the current privacy notice/i,
    );
    await expect(page.getByLabel("Plant name")).toHaveValue(
        "Keep Edits Solar GES",
    );
    await loadCurrent.click();

    // All typed edits are preserved; acknowledgement is unchecked for re-confirmation
    await expect(page.getByLabel("Plant name")).toHaveValue(
        "Keep Edits Solar GES",
    );
    await expect(page.getByRole("textbox", { name: "Province" })).toHaveValue(
        "Izmir",
    );
    await expect(page.getByLabel("Work email")).toHaveValue("ops@keep.example");
    await expect(page.getByLabel("Your role for this plant")).toHaveValue(
        "plant_owner",
    );
    await expect(page.getByRole("checkbox")).not.toBeChecked();
    await expect(page.locator("time")).toHaveAttribute(
        "datetime",
        "2027-01-05",
    );

    await page.getByRole("checkbox").check();
    await page.getByRole("button", { name: "Request comparison" }).click();
    await expect(
        page.getByRole("heading", { name: "Request received" }),
    ).toBeVisible();
    expect(submittedVersions).toEqual([
        legalCopy("en", "privacy").updated,
        "2027-01-05",
    ]);
});

test("response body timeout reports timeout instead of malformed reply and keeps edits for retry", async ({
    page,
}) => {
    await page.addInitScript(() => {
        const realFetch = window.fetch.bind(window);
        let calls = 0;
        window.fetch = (input: RequestInfo | URL, init?: RequestInit) => {
            const url =
                typeof input === "string"
                    ? input
                    : input instanceof URL
                      ? input.href
                      : input.url;
            if (url.endsWith("/api/proof-requests/")) {
                calls += 1;
                if (calls === 1) {
                    const signal = init?.signal;
                    return Promise.resolve({
                        status: 202,
                        headers: new Headers({
                            "Content-Type": "application/json",
                        }),
                        json: () =>
                            new Promise((_resolve, reject) => {
                                signal?.addEventListener("abort", () => {
                                    reject(
                                        new DOMException(
                                            "The operation was aborted.",
                                            "AbortError",
                                        ),
                                    );
                                });
                            }),
                    } as unknown as Response);
                }
            }
            return realFetch(input, init);
        };
    });
    await page.route("**/api/proof-requests/", (route) =>
        route.fulfill({
            status: 202,
            contentType: "application/json",
            json: {
                status: "received",
                message:
                    "We first check your authority for the plant and its settled data. If a comparison is prepared, we send its link to your work email.",
            },
        }),
    );

    await page.goto("/proof-request/");
    await page.getByLabel("Plant name").fill("Timeout Body GES");
    await page.getByRole("textbox", { name: "Province" }).fill("Bursa");
    await page.getByLabel("Work email").fill("ops@timeout.example");
    await page
        .getByLabel("Your role for this plant")
        .selectOption("aggregator");
    await page.getByRole("checkbox").check();

    await page.getByRole("button", { name: "Request comparison" }).click();
    await page.clock.fastForward(16_000);
    await expect(page.locator("main")).toContainText(/timed out/i);
    await expect(page.getByLabel("Plant name")).toHaveValue("Timeout Body GES");

    await page.getByRole("button", { name: "Request comparison" }).click();
    await expect(
        page.getByRole("heading", { name: "Request received" }),
    ).toBeVisible();
});

test("following the 403 guidance keeps every field and succeeds on resend in both TR and EN", async ({
    page,
}) => {
    for (const spec of [
        {
            path: "/tr/proof-request/",
            plantLabel: "Santral adı",
            provinceLabel: "İl",
            emailLabel: "İş e-postası",
            roleLabel: "Santraldeki göreviniz",
            submitLabel: "Karşılaştırma iste",
            receivedHeading: "Talebiniz alındı",
            expected403:
                "İstek kabul edilmedi. Yazdıklarınız duruyor, yeniden göndermeyi deneyin.",
            receivedMessage:
                "Önce santral adına yetkinizi ve uzlaştırma verisini kontrol ederiz. Karşılaştırma hazırlanırsa bağlantısını iş e-postanıza göndeririz.",
        },
        {
            path: "/proof-request/",
            plantLabel: "Plant name",
            provinceLabel: "Province",
            emailLabel: "Work email",
            roleLabel: "Your role for this plant",
            submitLabel: "Request comparison",
            receivedHeading: "Request received",
            expected403:
                "The request was not accepted. Your entries are still here, try sending it again.",
            receivedMessage:
                "We first check your authority for the plant and its settled data. If a comparison is prepared, we send its link to your work email.",
        },
    ] as const) {
        const bodies: Record<string, unknown>[] = [];
        await page.unroute("**/api/proof-requests/");
        await page.route("**/api/proof-requests/", (route) => {
            bodies.push(
                route.request().postDataJSON() as Record<string, unknown>,
            );
            if (bodies.length === 1) {
                return route.fulfill({
                    status: 403,
                    contentType: "application/json",
                    json: { code: "csrf_failed", message: "Forbidden" },
                });
            }
            return route.fulfill({
                status: 202,
                contentType: "application/json",
                json: { status: "received", message: spec.receivedMessage },
            });
        });

        await page.goto(spec.path);
        await page.getByLabel(spec.plantLabel).fill("Güneş Santrali");
        await page
            .getByRole("textbox", { name: spec.provinceLabel })
            .fill("Konya");
        await page.getByLabel(spec.emailLabel).fill("ops@firm.example");
        await page.getByLabel(spec.roleLabel).selectOption("trading_desk");
        await page.getByRole("checkbox").check();

        await page.getByRole("button", { name: spec.submitLabel }).click();
        const alert = page.locator("main [role='alert']");
        await expect(alert, spec.path).toHaveText(spec.expected403);
        await expect(alert, spec.path).not.toContainText(/refresh|yenile/i);

        // Following the message (re-sending directly) keeps every field intact
        await expect(page.getByLabel(spec.plantLabel)).toHaveValue(
            "Güneş Santrali",
        );
        await expect(
            page.getByRole("textbox", { name: spec.provinceLabel }),
        ).toHaveValue("Konya");
        await expect(page.getByLabel(spec.emailLabel)).toHaveValue(
            "ops@firm.example",
        );
        await expect(page.getByLabel(spec.roleLabel)).toHaveValue(
            "trading_desk",
        );
        await expect(page.getByRole("checkbox")).toBeChecked();

        await page.getByRole("button", { name: spec.submitLabel }).click();
        await expect(
            page.getByRole("heading", { name: spec.receivedHeading }),
        ).toBeVisible();
        await expect(page.locator("main")).toContainText(spec.receivedMessage);
        expect(bodies).toHaveLength(2);
        expect(bodies[1]).toEqual(bodies[0]);
    }
});

test("proof request page has no horizontal overflow at 390 and 1440 in TR and EN", async ({
    page,
}) => {
    for (const width of [390, 1440]) {
        await page.setViewportSize({ width, height: 844 });
        for (const path of ["/proof-request/", "/tr/proof-request/"]) {
            await page.goto(path);
            const overflow = await page.evaluate(
                () => document.documentElement.scrollWidth > window.innerWidth,
            );
            expect(overflow, `${path}@${width}`).toBe(false);
        }
    }
});

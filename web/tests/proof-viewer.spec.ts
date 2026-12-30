import { readFileSync } from "node:fs";
import credit from "../src/lib/forecast-credits.json";
import { expect, test } from "./support/test";

const SAMPLE_TOKEN = "pyr_proof_ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefg0123456789";
const SECOND_TOKEN = "pyr_proof_0123456789abcdefghijklmnopqrstuvwxyzABCDEFG";

// Pages the server renders, pinned by tests/test_customer_proof_payload.py.
const [PLAN_CLOSER, FORECAST_CLOSER] = ["plan", "forecast"].map((name) =>
    readFileSync(
        `../tests/fixtures/customer_proof_${name}_closer.html`,
        "utf8",
    ),
) as [string, string];

function sampleSheetHtml(plantName: string): string {
    return PLAN_CLOSER.replaceAll("Örnek Ova GES", plantName);
}

function readyResponse(plantName = "Örnek Ova GES") {
    return {
        expires_at: "2027-03-02T12:00:00Z",
        proof: { kind: "evidence", status: "ready" },
        html: sampleSheetHtml(plantName),
    };
}

test("viewer runs outside AppRoot, strips token from session history, mounts nonced server sheet, hides chrome in print, and keeps token out of URLs, Referer, storage, and console", async ({
    page,
}) => {
    const requests: {
        url: string;
        method: string;
        headers: Record<string, string>;
    }[] = [];
    const cspViolations: string[] = [];
    const consoleMessages: string[] = [];
    page.on("console", (msg) => consoleMessages.push(msg.text()));
    await page.addInitScript(() => {
        window.addEventListener("securitypolicyviolation", (event) => {
            (window as unknown as { __csp?: string[] }).__csp ??= [];
            (window as unknown as { __csp: string[] }).__csp.push(
                `${event.violatedDirective}:${event.blockedURI}`,
            );
        });
    });

    await page.route("**/api/session/", (route) => {
        requests.push({
            url: route.request().url(),
            method: route.request().method(),
            headers: route.request().headers(),
        });
        return route.abort();
    });
    await page.route("**/api/csp-reports/", (route) => {
        cspViolations.push(route.request().postData() ?? "csp");
        return route.fulfill({ status: 204 });
    });

    let releaseView: () => void = () => {};
    let postedBody: Record<string, unknown> | null = null;
    await page.route("**/api/proofs/view/", async (route) => {
        const req = route.request();
        requests.push({
            url: req.url(),
            method: req.method(),
            headers: req.headers(),
        });
        postedBody = req.postDataJSON() as Record<string, unknown>;
        await new Promise<void>((resolve) => {
            releaseView = resolve;
        });
        await route.fulfill({
            status: 200,
            contentType: "application/json",
            json: readyResponse(
                "Uzun &lt;script&gt;x&lt;/script&gt; Güneş Enerji Santrali A.Ş.",
            ),
        });
    });

    await page.goto(`/app/proof/#token=${SAMPLE_TOKEN}`, {
        waitUntil: "domcontentloaded",
    });

    // Token is stripped synchronously BEFORE fetch completes!
    await expect.poll(() => page.url()).toMatch(/\/app\/proof\/$/);
    expect(page.url()).not.toContain(SAMPLE_TOKEN);
    await expect.poll(() => postedBody).toEqual({ token: SAMPLE_TOKEN });

    releaseView();

    const mountedMain = page.locator("main.proof-sheet[lang='tr']");
    await expect(mountedMain).toBeVisible();
    await expect(mountedMain).toContainText("1,047 MWh");
    await expect(mountedMain.locator(".credits strong")).toHaveText(
        credit.ecmwf,
    );
    for (const [name, href] of Object.entries({
        ...credit.links,
        "Veri kaynakları": "https://pyracast.app/tr/veri-kaynaklari/",
    })) {
        await expect(
            mountedMain.getByRole("link", { name, exact: true }),
        ).toHaveAttribute("href", href);
    }
    await expect(mountedMain.locator("svg.brand-mark")).toBeVisible();
    await expect(mountedMain).toContainText(
        "Uzun <script>x</script> Güneş Enerji Santrali A.Ş.",
    );
    await expect(page.locator("#pv-expiry")).toContainText("2 March 2027");
    await expect(page.locator("#pv-expiry")).toContainText("15:00");
    await expect(page.locator("#pv-expiry")).toContainText("Istanbul time");
    await expect(page.locator("#pv-lang-note")).toContainText(
        "The comparison report below is in Turkish.",
    );
    await expect(
        page.getByRole("button", { name: "Print / Save PDF" }),
    ).toBeVisible();

    // Verify no session call, no token in storage/URL/console/DOM, zero CSP violations
    expect(requests.map((r) => new URL(r.url).pathname)).toEqual([
        "/api/proofs/view/",
    ]);
    expect(requests[0]!.headers["referer"]).toBeUndefined();
    expect(requests[0]!.headers["cookie"]).toBeUndefined();
    expect(requests[0]!.headers["accept-language"]).toBe("en");
    expect(cspViolations).toEqual([]);

    const trace = await page.evaluate((marker) => {
        const storage = [
            ...Object.entries(localStorage),
            ...Object.entries(sessionStorage),
        ].flat();
        return {
            inUrl: window.location.href.includes(marker),
            inHtml: document.documentElement.outerHTML.includes(marker),
            inStorage: storage.some((s) => s.includes(marker)),
            csp: (window as unknown as { __csp?: string[] }).__csp ?? [],
            hasNextScript: document.querySelectorAll("script[src*='/_next/']")
                .length,
        };
    }, SAMPLE_TOKEN);
    expect(trace).toEqual({
        inUrl: false,
        inHtml: false,
        inStorage: false,
        csp: [],
        hasNextScript: 0,
    });
    expect(consoleMessages.join("\n")).not.toContain(SAMPLE_TOKEN);

    // Print media hides controls and expiry while keeping sheet visible
    await page.emulateMedia({ media: "print" });
    await expect(page.locator("header[data-proof-chrome]")).toBeHidden();
    await expect(mountedMain).toBeVisible();
    await page.emulateMedia({ media: "screen" });

    // Reload after stripping requires reopening the original link
    await page.reload();
    await expect(
        page.getByRole("heading", {
            name: "This comparison link is unavailable",
        }),
    ).toBeVisible();
    await expect(page.locator("main.proof-sheet")).toHaveCount(0);
});

test("viewer rejects query credentials, malformed fragments, untrusted HTML, and handles transient retry vs terminal drop", async ({
    page,
}) => {
    let viewCalls = 0;
    await page.route("**/api/proofs/view/", (route) => {
        viewCalls += 1;
        return route.fulfill({
            status: 404,
            contentType: "application/json",
            json: { code: "proof_unavailable", message: "Unavailable" },
        });
    });

    // Query credential is rejected and stripped without calling API
    await page.goto(`/app/proof/?token=${SAMPLE_TOKEN}`);
    expect(page.url()).toMatch(/\/app\/proof\/$/);
    expect(page.url()).not.toContain(SAMPLE_TOKEN);
    await expect(
        page.getByRole("heading", {
            name: "This comparison link is unavailable",
        }),
    ).toBeVisible();
    await expect(
        page.getByRole("button", { name: "Print / Save PDF" }),
    ).toBeHidden();
    expect(viewCalls).toBe(0);

    // Malformed fragment is stripped immediately without calling API
    await page.goto("/app/proof/#token=broken_marker&extra=1");
    expect(page.url()).toMatch(/\/app\/proof\/$/);
    await expect(
        page.getByRole("heading", {
            name: "This comparison link is unavailable",
        }),
    ).toBeVisible();
    expect(viewCalls).toBe(0);

    // Valid-shaped wrong token gets 404 -> unified unavailable message, no retry button
    await page.goto(`/app/proof/#token=${SAMPLE_TOKEN}`);
    await expect(
        page.getByRole("heading", {
            name: "This comparison link is unavailable",
        }),
    ).toBeVisible();
    await expect(page.getByRole("button", { name: "Try again" })).toBeHidden();
    expect(viewCalls).toBe(1);

    // Untrusted HTML in 200 fails closed and mounts nothing
    const sheet = (css: string, body: string) =>
        `<style>${css}</style><main class="proof-sheet" lang="tr">${body}</main>`;
    const loaded: string[] = [];
    page.on("request", (request) => {
        if (request.url().includes("leak")) loaded.push(request.url());
    });
    for (const html of [
        PLAN_CLOSER.replace("https://open-meteo.com/", "https://example.org/"),
        PLAN_CLOSER.replace(
            "Weather data by Open-Meteo.com",
            "Different label",
        ),
        sheet(".proof-sheet{}", "<script>window.__xss=1</script><p>x</p>"),
        sheet(
            ".proof-sheet{}",
            '<svg viewBox="0 0 9 9"><path fill="url(leak#a)" d="M0 0H9V9Z"/></svg>',
        ),
        sheet('.proof-sheet{background:image-set("leak.png" 1x)}', "<p>x</p>"),
        sheet(".proof-sheet{background:u\\72l(leak.png)}", "<p>x</p>"),
    ]) {
        await page.unroute("**/api/proofs/view/");
        await page.route("**/api/proofs/view/", (route) =>
            route.fulfill({
                status: 200,
                contentType: "application/json",
                json: { ...readyResponse(), html },
            }),
        );
        await page.goto("about:blank");
        await page.goto(`/app/proof/#token=${SAMPLE_TOKEN}`);
        await expect(page.locator("#pv-status")).toContainText(
            "unexpected reply",
        );
        await expect(page.locator("main.proof-sheet")).toHaveCount(0);
    }
    expect(loaded).toEqual([]);
    expect(
        await page.evaluate(
            () => (window as unknown as { __xss?: number }).__xss,
        ),
    ).toBeUndefined();

    // The fuller report opens too
    await page.unroute("**/api/proofs/view/");
    await page.route("**/api/proofs/view/", (route) =>
        route.fulfill({
            status: 200,
            contentType: "application/json",
            json: { ...readyResponse(), html: FORECAST_CLOSER },
        }),
    );
    await page.goto("about:blank");
    await page.goto(`/app/proof/#token=${SAMPLE_TOKEN}`);
    await expect(page.locator("main.proof-sheet .rankings > div")).toHaveCount(
        3,
    );

    // Transient 429 -> keeps token for explicit retry -> then succeeds on retry
    let attempt = 0;
    await page.unroute("**/api/proofs/view/");
    await page.route("**/api/proofs/view/", (route) => {
        attempt += 1;
        if (attempt === 1) {
            return route.fulfill({
                status: 429,
                headers: { "Retry-After": "45" },
                contentType: "application/json",
                json: { code: "throttled", retry_after: 45 },
            });
        }
        return route.fulfill({
            status: 200,
            contentType: "application/json",
            json: readyResponse("Retry Success GES"),
        });
    });
    await page.goto(`/app/proof/#token=${SAMPLE_TOKEN}`);
    await expect(page.locator("#pv-status")).toContainText("45 seconds");
    const retry = page.getByRole("button", { name: "Try again" });
    await expect(retry).toBeVisible();
    await retry.click();
    await expect(page.locator("main.proof-sheet")).toContainText(
        "Retry Success GES",
    );
    expect(attempt).toBe(2);
});

test("hashchange clears old report, ignores stale completion, and pagehide/back never replays sensitive content", async ({
    page,
}) => {
    let slowStarted = false;
    let releaseSlow: () => void = () => {};
    await page.route("**/api/proofs/view/", async (route) => {
        const body = route.request().postDataJSON() as { token?: string };
        if (body.token === SAMPLE_TOKEN) {
            slowStarted = true;
            await new Promise<void>((resolve) => {
                releaseSlow = resolve;
            });
            await route.fulfill({
                status: 200,
                contentType: "application/json",
                json: readyResponse("FIRST-SLOW-PLANT"),
            });
            return;
        }
        await route.fulfill({
            status: 200,
            contentType: "application/json",
            json: readyResponse("SECOND-FAST-PLANT"),
        });
    });

    await page.goto(`/app/proof/#token=${SAMPLE_TOKEN}`, {
        waitUntil: "domcontentloaded",
    });
    await expect.poll(() => slowStarted).toBe(true);

    // Switch hash to second token while first is still in flight
    await page.evaluate((nextToken) => {
        window.location.hash = `#token=${nextToken}`;
    }, SECOND_TOKEN);

    await expect(page.locator("main.proof-sheet")).toContainText(
        "SECOND-FAST-PLANT",
    );

    // Now resolve the first (stale) request: it must NOT overwrite the second sheet
    releaseSlow();
    await expect(page.locator("main.proof-sheet")).toContainText(
        "SECOND-FAST-PLANT",
    );
    await expect(page.locator("main.proof-sheet")).not.toContainText(
        "FIRST-SLOW-PLANT",
    );

    // Navigate away and go Back: must never replay the sheet
    await page.goto("/contact/");
    await page.goBack();
    await expect(
        page.getByRole("heading", {
            name: "This comparison link is unavailable",
        }),
    ).toBeVisible();
    await expect(page.locator("main.proof-sheet")).toHaveCount(0);
});

test("same-document Back clears report B and ignores delayed B response", async ({
    page,
}) => {
    let holdSecond = false;
    let releaseSecond: () => void = () => {};
    let secondStarted = false;
    await page.route("**/api/proofs/view/", async (route) => {
        const body = route.request().postDataJSON() as { token?: string };
        if (body.token === SAMPLE_TOKEN) {
            await route.fulfill({
                status: 200,
                contentType: "application/json",
                json: readyResponse("PLANT-A"),
            });
            return;
        }
        if (holdSecond) {
            secondStarted = true;
            await new Promise<void>((resolve) => {
                releaseSecond = resolve;
            });
        }
        await route.fulfill({
            status: 200,
            contentType: "application/json",
            json: readyResponse("PLANT-B"),
        });
    });

    // Completed B -> same-document Back must clear B and show unavailable
    await page.goto(`/app/proof/#token=${SAMPLE_TOKEN}`);
    await expect(page.locator("main.proof-sheet")).toContainText("PLANT-A");
    await page.evaluate((nextToken) => {
        window.location.hash = `#token=${nextToken}`;
    }, SECOND_TOKEN);
    await expect(page.locator("main.proof-sheet")).toContainText("PLANT-B");
    await page.goBack();
    await expect(
        page.getByRole("heading", {
            name: "This comparison link is unavailable",
        }),
    ).toBeVisible();
    await expect(page.locator("main.proof-sheet")).toHaveCount(0);

    // Delayed B -> same-document Back before B resolves -> releasing B must NOT mount B
    holdSecond = true;
    await page.goto(`/app/proof/#token=${SAMPLE_TOKEN}`);
    await expect(page.locator("main.proof-sheet")).toContainText("PLANT-A");
    await page.evaluate((nextToken) => {
        window.location.hash = `#token=${nextToken}`;
    }, SECOND_TOKEN);
    await expect.poll(() => secondStarted).toBe(true);
    await page.goBack();
    await expect(
        page.getByRole("heading", {
            name: "This comparison link is unavailable",
        }),
    ).toBeVisible();
    releaseSecond();
    await page.waitForTimeout(100);
    await expect(page.locator("main.proof-sheet")).toHaveCount(0);
    await expect(
        page.getByRole("heading", {
            name: "This comparison link is unavailable",
        }),
    ).toBeVisible();
});

test("response body timeout preserves token and offers manual retry", async ({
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
            if (url.endsWith("/api/proofs/view/")) {
                calls += 1;
                if (calls === 1) {
                    const signal = init?.signal;
                    return Promise.resolve({
                        status: 200,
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
    await page.route("**/api/proofs/view/", (route) =>
        route.fulfill({
            status: 200,
            contentType: "application/json",
            json: readyResponse("BODY-TIMEOUT-RETRY-GES"),
        }),
    );

    await page.goto(`/app/proof/#token=${SAMPLE_TOKEN}`);
    await page.clock.fastForward(16_000);
    await expect(page.locator("#pv-status")).toContainText("timed out");
    const retry = page.getByRole("button", { name: "Try again" });
    await expect(retry).toBeVisible();
    await retry.click();
    await expect(page.locator("main.proof-sheet")).toContainText(
        "BODY-TIMEOUT-RETRY-GES",
    );
});

test.describe("Turkish viewer", () => {
    test.use({ locale: "tr-TR" });

    test("viewer renders Turkish chrome and fits 390 and 1440 without horizontal overflow", async ({
        page,
    }) => {
        await page.route("**/api/proofs/view/", (route) =>
            route.fulfill({
                status: 200,
                contentType: "application/json",
                json: readyResponse(
                    "Çok Uzun İsimli Anadolu Yenilenebilir Güneş Enerji Santrali A.Ş.",
                ),
            }),
        );

        for (const width of [390, 1440]) {
            await page.setViewportSize({ width, height: 844 });
            await page.goto(`/app/proof/#token=${SAMPLE_TOKEN}`);
            await expect(page.locator("html")).toHaveAttribute("lang", "tr");
            await expect(page.locator("main.proof-sheet")).toBeVisible();
            await expect(
                page.getByRole("button", { name: "Yazdır / PDF kaydet" }),
            ).toBeVisible();
            await expect(page.locator("#pv-expiry")).toContainText(
                "İstanbul saati",
            );
            const overflow = await page.evaluate(
                () => document.documentElement.scrollWidth > window.innerWidth,
            );
            expect(overflow, `viewer@${width}`).toBe(false);
        }
    });
});

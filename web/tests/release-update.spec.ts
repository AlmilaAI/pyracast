import { expect, test, type Page } from "./support/test";
import { accessibilityViolations } from "./support/accessibility";
import {
    answers,
    openPlant,
    serveDirectProduction,
    serveImport,
    signIn,
} from "./support/plant-screens";

const POLL_INTERVAL_MS = 5 * 60_000;
const NEW_BUILD = "next-release-build";

test.use({ timezoneId: "Europe/Istanbul" });

async function markDocument(page: Page) {
    await page.evaluate(() => {
        Object.assign(window, { releaseTestMarker: true });
    });
}

function isMarked(page: Page) {
    return page.evaluate(() => "releaseTestMarker" in window);
}

async function setVisibility(page: Page, state: "hidden" | "visible") {
    await page.evaluate((next) => {
        Object.defineProperty(document, "visibilityState", {
            configurable: true,
            value: next,
        });
        document.dispatchEvent(
            new Event("visibilitychange", { bubbles: true }),
        );
    }, state);
}

async function serveVersion(
    page: Page,
    next: () =>
        { build: string } | { status: number; body?: string } | { fail: true },
) {
    let requests = 0;
    await page.route("**/app/version/", (route) => {
        requests++;
        const reply = next();
        if ("fail" in reply) return route.abort("failed");
        if ("status" in reply)
            return route.fulfill({
                status: reply.status,
                contentType: "text/plain",
                body: reply.body ?? "error",
            });
        return route.fulfill({
            status: 200,
            headers: { "Cache-Control": "private, no-store" },
            json: reply,
        });
    });
    return () => requests;
}

const releaseRegion = (page: Page, language: "en" | "tr" = "en") =>
    page.getByRole("region", {
        name:
            language === "tr" ? "Yeni sürüm hazır." : "A new version is ready.",
    });

test("version endpoint serves a non-empty build identifier uncached", async ({
    request,
}) => {
    const response = await request.get("/app/version/");
    expect(response.status()).toBe(200);
    expect(response.headers()["cache-control"]).toContain("no-store");
    expect(response.headers()["x-robots-tag"]).toBe("noindex, nofollow");
    const payload = (await response.json()) as { build?: unknown };
    expect(typeof payload.build).toBe("string");
    expect(payload.build).toMatch(/^[0-9a-f]{16}$/);
});

test("hidden tab without unsaved input reloads at once on a newer release and keeps the URL selection", async ({
    page,
}) => {
    await signIn(page);
    let build: string | null = null;
    await page.route("**/app/version/", async (route) => {
        if (build === null) return route.fallback();
        return route.fulfill({ json: { build } });
    });

    const address = "/app/w/1/plants/11/forecast/?date=2026-11-11";
    await page.goto(address);
    await expect(
        page.getByRole("heading", { level: 1, name: "East array" }),
    ).toBeVisible();
    await expect(page.getByLabel("Forecast date")).toHaveValue("2026-11-11");
    await markDocument(page);

    await setVisibility(page, "hidden");
    build = NEW_BUILD;
    const loaded = page.waitForEvent("load");
    await page.clock.runFor(POLL_INTERVAL_MS);
    await loaded;

    expect(await isMarked(page)).toBe(false);
    expect(new URL(page.url()).pathname + new URL(page.url()).search).toBe(
        address,
    );
    await expect(page.getByLabel("Forecast date")).toHaveValue("2026-11-11");
});

test("visible tab without unsaved input reloads on the polling interval and when becoming visible again", async ({
    page,
}) => {
    await signIn(page);
    let build = NEW_BUILD;
    await serveVersion(page, () => ({ build }));

    const address = "/app/w/1/plants/11/forecast/?date=2026-11-12";
    await page.goto(address);
    await expect(
        page.getByRole("heading", { level: 1, name: "East array" }),
    ).toBeVisible();
    await markDocument(page);

    const firstLoad = page.waitForEvent("load");
    await page.clock.runFor(POLL_INTERVAL_MS);
    await firstLoad;

    expect(await isMarked(page)).toBe(false);
    expect(new URL(page.url()).pathname + new URL(page.url()).search).toBe(
        address,
    );

    // Another newer release arrives while hidden, then tab becomes visible again.
    await expect(
        page.getByRole("heading", { level: 1, name: "East array" }),
    ).toBeVisible();
    await markDocument(page);
    build = "third-release-build";
    await setVisibility(page, "hidden");
    const secondLoad = page.waitForEvent("load");
    await setVisibility(page, "visible");
    await secondLoad;

    expect(await isMarked(page)).toBe(false);
    expect(new URL(page.url()).pathname + new URL(page.url()).search).toBe(
        address,
    );
});

for (const language of ["en", "tr"] as const) {
    test(`visible tab with unsaved input keeps input, shows a one-line notice at 390 px, announces once and reloads on action (${language})`, async ({
        page,
    }) => {
        await page.setViewportSize({ width: 390, height: 844 });
        await signIn(page, { language });
        await serveDirectProduction(page, answers());
        const countRequests = await serveVersion(page, () => ({
            build: NEW_BUILD,
        }));

        await openPlant(page, language === "tr" ? "Üretim" : "Production");
        const editButton = page.getByRole("button", {
            name: language === "tr" ? /^08:00.*düzenle/i : /^Edit 08:00/,
        });
        await editButton.click();
        const input = page
            .locator(".production-row-editor")
            .getByRole("textbox")
            .first();
        await input.fill("0,5");
        await markDocument(page);

        const announcements = await page.evaluate(() => {
            const seen: string[] = [];
            const region = document.querySelector("[data-live-region]");
            if (region) {
                const observer = new MutationObserver(() => {
                    const text = region.textContent?.trim();
                    if (text) seen.push(text);
                });
                observer.observe(region, {
                    subtree: true,
                    childList: true,
                    characterData: true,
                });
            }
            Object.assign(window, { releaseAnnouncements: seen });
            return true;
        });
        expect(announcements).toBe(true);

        const url = page.url();
        await setVisibility(page, "visible");

        const notice = releaseRegion(page, language);
        const expectedMessage =
            language === "tr" ? "Yeni sürüm hazır." : "A new version is ready.";
        const expectedAction = language === "tr" ? "Yenile" : "Reload";
        await expect(notice).toBeVisible();
        await expect(notice).toContainText(expectedMessage);
        const action = notice.getByRole("button", {
            name: expectedAction,
            exact: true,
        });
        await expect(action).toBeVisible();
        expect(await isMarked(page)).toBe(true);
        await expect(input).toHaveValue("0,5");

        // Becoming hidden while input is still unsaved must not auto-reload.
        await setVisibility(page, "hidden");
        await page.clock.runFor(POLL_INTERVAL_MS);
        expect(await isMarked(page)).toBe(true);
        await expect(input).toHaveValue("0,5");

        // A further poll while visible does not announce again.
        const before = countRequests();
        await setVisibility(page, "visible");
        await expect.poll(() => countRequests()).toBeGreaterThan(before);

        const spoken = await page.evaluate(
            (expected) =>
                (
                    window as unknown as { releaseAnnouncements?: string[] }
                ).releaseAnnouncements?.filter((item) => item === expected) ??
                [],
            expectedMessage,
        );
        expect(spoken).toEqual([expectedMessage]);

        // Phone-first geometry: one line at 390 px, no sideways scroll, no overlap with controls.
        const geometry = await notice.evaluate((element) => {
            const text = element.querySelector("p")!;
            const button = element.querySelector("button")!;
            const textRect = text.getBoundingClientRect();
            const buttonRect = button.getBoundingClientRect();
            const barRect = element.getBoundingClientRect();
            const lineHeight = parseFloat(getComputedStyle(text).lineHeight);
            const shell = document.querySelector(".shell");
            const shellTop = shell ? shell.getBoundingClientRect().top : null;
            return {
                overflow:
                    document.documentElement.scrollWidth > window.innerWidth,
                textLines: Math.round(textRect.height / lineHeight),
                sameRow:
                    Math.abs(
                        textRect.top +
                            textRect.height / 2 -
                            (buttonRect.top + buttonRect.height / 2),
                    ) < 4,
                barBottom: barRect.bottom,
                shellTop,
                buttonHeight: buttonRect.height,
            };
        });
        expect(geometry.overflow).toBe(false);
        expect(geometry.textLines).toBe(1);
        expect(geometry.sameRow).toBe(true);
        expect(geometry.buttonHeight).toBeGreaterThanOrEqual(44);
        expect(geometry.shellTop).not.toBeNull();
        expect(geometry.barBottom).toBeLessThanOrEqual(geometry.shellTop! + 1);

        expect(await accessibilityViolations(page, ".release-notice")).toEqual(
            [],
        );

        const loaded = page.waitForEvent("load");
        await action.click();
        await loaded;
        expect(await isMarked(page)).toBe(false);
        expect(page.url()).toBe(url);
    });
}

test("active file upload delays auto-reload and shows the notice instead", async ({
    page,
}) => {
    await signIn(page);
    await serveImport(page);
    let releaseUpload!: () => void;
    const uploadHold = new Promise<void>((resolve) => {
        releaseUpload = resolve;
    });
    let uploadStarted!: () => void;
    const uploadReached = new Promise<void>((resolve) => {
        uploadStarted = resolve;
    });
    await page.route("**/production/imports/", async (route) => {
        if (route.request().method() !== "POST") return route.fallback();
        uploadStarted();
        await uploadHold;
        return route.fallback();
    });
    await serveVersion(page, () => ({ build: NEW_BUILD }));

    await openPlant(page, "Production");
    const chooseButton = page
        .locator("#production-import")
        .getByRole("button", { name: "Import a file", exact: true });
    await expect(chooseButton).toBeVisible();
    await markDocument(page);

    const chooser = page.waitForEvent("filechooser");
    await chooseButton.click();
    const picked = await chooser;
    await picked.setFiles({
        name: "meter.csv",
        mimeType: "text/csv",
        buffer: Buffer.from("time,energy\n2026-11-09 08:00,1\n"),
    });
    await uploadReached;

    await setVisibility(page, "visible");
    await expect(releaseRegion(page)).toBeVisible();
    expect(await isMarked(page)).toBe(true);

    releaseUpload();
});

test("active passkey prompt delays auto-reload and shows the notice instead", async ({
    page,
}) => {
    await signIn(page);
    await page.route("**/api/auth/browser/v1/account/authenticators", (route) =>
        route.fulfill({ json: { status: 200, data: [] } }),
    );
    await page.route(
        "**/api/auth/browser/v1/account/authenticators/webauthn?passwordless=true",
        (route) =>
            route.fulfill({
                json: {
                    status: 200,
                    data: {
                        creation_options: {
                            publicKey: {
                                rp: { name: "Pyracast", id: "127.0.0.1" },
                                user: {
                                    id: "AQID",
                                    name: "ada@example.test",
                                    displayName: "Ada",
                                },
                                challenge: "AQID",
                                pubKeyCredParams: [
                                    { type: "public-key", alg: -7 },
                                ],
                            },
                        },
                    },
                },
            }),
    );
    await page.addInitScript(() => {
        Object.defineProperty(navigator.credentials, "create", {
            configurable: true,
            value: () =>
                new Promise((_resolve, reject) => {
                    Object.assign(window, {
                        cancelPasskeyPrompt: () =>
                            reject(
                                new DOMException(
                                    "Cancelled",
                                    "NotAllowedError",
                                ),
                            ),
                    });
                }),
        });
    });
    await serveVersion(page, () => ({ build: NEW_BUILD }));

    await page.goto("/app/account/");
    await expect(
        page.getByRole("button", { name: "Add a passkey", exact: true }),
    ).toBeVisible();
    await markDocument(page);

    await page
        .getByRole("button", { name: "Add a passkey", exact: true })
        .click();
    await expect
        .poll(() => page.evaluate(() => "cancelPasskeyPrompt" in window))
        .toBe(true);

    await setVisibility(page, "visible");
    await expect(releaseRegion(page)).toBeVisible();
    expect(await isMarked(page)).toBe(true);

    await page.evaluate(() => {
        (
            window as unknown as { cancelPasskeyPrompt?: () => void }
        ).cancelPasskeyPrompt?.();
    });
});

test("reloads at most once for one release and never reloads when the signal cannot be read", async ({
    page,
}) => {
    await signIn(page);
    let reply:
        { build: string } | { status: number; body?: string } | { fail: true } =
        { fail: true };
    const countRequests = await serveVersion(page, () => reply);

    await page.goto("/app/");
    await expect(
        page.getByRole("button", { name: /East array/ }),
    ).toBeVisible();
    await markDocument(page);

    // Unreadable signals: network error, 503, non-JSON, empty build.
    for (const unreadable of [
        { fail: true as const },
        { status: 503, body: "maintenance" },
        { status: 200, body: "<html>not json</html>" },
        { build: "" },
    ]) {
        reply = unreadable;
        const before = countRequests();
        await setVisibility(page, "visible");
        await expect.poll(() => countRequests()).toBeGreaterThan(before);
        expect(await isMarked(page)).toBe(true);
        await expect(releaseRegion(page)).toBeHidden();
    }

    // Valid newer release: reloads once.
    reply = { build: NEW_BUILD };
    const loaded = page.waitForEvent("load");
    await setVisibility(page, "visible");
    await loaded;
    expect(await isMarked(page)).toBe(false);

    // After reloading once, even if the server still reports the same build, never loop.
    await expect(
        page.getByRole("button", { name: /East array/ }),
    ).toBeVisible();
    await markDocument(page);

    const beforeSecond = countRequests();
    await setVisibility(page, "visible");
    await expect.poll(() => countRequests()).toBeGreaterThan(beforeSecond);
    await page.clock.runFor(POLL_INTERVAL_MS);
    expect(await isMarked(page)).toBe(true);
});

test("clears the notice when the server returns to the current build and falls back to the notice if sessionStorage is unavailable", async ({
    page,
}) => {
    await signIn(page);
    await serveDirectProduction(page, answers());
    let serveNew = true;
    await page.route("**/app/version/", (route) =>
        serveNew
            ? route.fulfill({ json: { build: NEW_BUILD } })
            : route.fallback(),
    );

    await openPlant(page, "Production");
    await page.getByRole("button", { name: /^Edit 08:00/ }).click();
    await page
        .locator(".production-row-editor")
        .getByRole("textbox")
        .first()
        .fill("0,5");
    await markDocument(page);

    await setVisibility(page, "visible");
    await expect(releaseRegion(page)).toBeVisible();

    // Server returns to the running build -> notice clears.
    serveNew = false;
    await setVisibility(page, "visible");
    await expect(releaseRegion(page)).toBeHidden();

    // Save input so the form is clean, disable sessionStorage, and announce a new build:
    // without persistent no-loop storage, the tab shows the notice instead of auto-reloading.
    await page
        .locator(".production-row-editor")
        .getByRole("button", { name: "Save", exact: true })
        .click();
    await expect(page.getByText("Saved.", { exact: true })).toBeVisible();
    await page.evaluate(() => {
        Object.defineProperty(window, "sessionStorage", {
            configurable: true,
            get() {
                throw new DOMException("Blocked", "SecurityError");
            },
        });
    });
    serveNew = true;
    await setVisibility(page, "visible");
    await expect(releaseRegion(page)).toBeVisible();
    expect(await isMarked(page)).toBe(true);
});

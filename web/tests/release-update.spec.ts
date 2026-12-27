import type { Route } from "@playwright/test";
import { expect, test, type Page } from "./support/test";
import { accessibilityViolations } from "./support/accessibility";
import {
    answers,
    serveDirectProduction,
    signIn,
} from "./support/plant-screens";

const POLL_INTERVAL_MS = 5 * 60_000;
const REQUEST_TIMEOUT_MS = 10_000;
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

type VersionReply =
    | { build: string }
    | { status: number; body?: string }
    | { fail: true }
    | { passthrough: true };

async function serveVersion(page: Page, next: () => VersionReply) {
    let requests = 0;
    await page.route("**/app/version/", (route) => {
        requests++;
        const reply = next();
        if ("passthrough" in reply) return route.fallback();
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

async function recordAnnouncements(page: Page) {
    const installed = await page.evaluate(() => {
        const seen: string[] = [];
        const region = document.querySelector("[data-live-region]");
        if (!region) return false;
        const observer = new MutationObserver(() => {
            const text = region.textContent?.trim();
            if (text) seen.push(text);
        });
        observer.observe(region, {
            subtree: true,
            childList: true,
            characterData: true,
        });
        Object.assign(window, { releaseAnnouncements: seen });
        return true;
    });
    expect(installed).toBe(true);
}

function spokenMessages(page: Page, expected: string) {
    return page.evaluate(
        (message) =>
            (
                window as unknown as { releaseAnnouncements?: string[] }
            ).releaseAnnouncements?.filter((item) => item === message) ?? [],
        expected,
    );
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

test("visible and hidden tabs never reload by themselves, ignore unreadable signals, and show no notice after reloading into the matching build", async ({
    page,
}) => {
    await signIn(page);
    let reply: VersionReply = { fail: true };
    const countRequests = await serveVersion(page, () => reply);

    const address = "/app/w/1/plants/11/forecast/?date=2026-11-11";
    await page.goto(address);
    await expect(
        page.getByRole("heading", { level: 1, name: "East array" }),
    ).toBeVisible();
    await expect(page.getByLabel("Day", { exact: true })).toHaveValue(
        "2026-11-11",
    );
    await markDocument(page);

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

    // A hidden tab does not poll /app/version/ and never reloads by itself.
    reply = { build: NEW_BUILD };
    await setVisibility(page, "hidden");
    const beforeHidden = countRequests();
    await page.clock.runFor(2 * POLL_INTERVAL_MS);
    expect(countRequests()).toBe(beforeHidden);
    await expect(releaseRegion(page)).toBeHidden();
    expect(await isMarked(page)).toBe(true);

    // Returning to visibility checks at once, shows the notice, and visible polls never reload by themselves.
    await setVisibility(page, "visible");
    await expect.poll(() => countRequests()).toBeGreaterThan(beforeHidden);
    await expect(releaseRegion(page)).toBeVisible();
    expect(await isMarked(page)).toBe(true);
    const beforePoll = countRequests();
    await page.clock.runFor(POLL_INTERVAL_MS);
    await expect.poll(() => countRequests()).toBeGreaterThan(beforePoll);
    expect(await isMarked(page)).toBe(true);
    await expect(releaseRegion(page)).toBeVisible();

    // Server returns to the running build -> notice clears.
    reply = { passthrough: true };
    const beforeRollback = countRequests();
    await setVisibility(page, "visible");
    await expect.poll(() => countRequests()).toBeGreaterThan(beforeRollback);
    await expect(releaseRegion(page)).toBeHidden();
    expect(await isMarked(page)).toBe(true);

    // Newer release appears again; explicit Reload loads the matching build once without looping.
    reply = { build: NEW_BUILD };
    await setVisibility(page, "visible");
    const notice = releaseRegion(page);
    await expect(notice).toBeVisible();
    reply = { passthrough: true };
    const loaded = page.waitForEvent("load");
    await notice.getByRole("button", { name: "Reload", exact: true }).click();
    await loaded;

    expect(await isMarked(page)).toBe(false);
    expect(new URL(page.url()).pathname + new URL(page.url()).search).toBe(
        address,
    );
    await expect(page.getByLabel("Day", { exact: true })).toHaveValue(
        "2026-11-11",
    );
    await markDocument(page);

    const beforeAfterReload = countRequests();
    await setVisibility(page, "visible");
    await expect.poll(() => countRequests()).toBeGreaterThan(beforeAfterReload);
    await page.clock.runFor(POLL_INTERVAL_MS);
    await expect(releaseRegion(page)).toBeHidden();
    expect(await isMarked(page)).toBe(true);
});

test("after a newer release the next in-app navigation loads a full document with query kept, and unsaved input still asks first", async ({
    page,
}) => {
    await signIn(page);
    await serveDirectProduction(page, answers());
    let reply: VersionReply = { build: NEW_BUILD };
    await serveVersion(page, () => reply);

    await page.goto("/app/w/1/plants/11/forecast/?date=2026-11-11");
    await expect(
        page.getByRole("heading", { level: 1, name: "East array" }),
    ).toBeVisible();
    await expect(page.getByLabel("Day", { exact: true })).toHaveValue(
        "2026-11-11",
    );
    await markDocument(page);

    await setVisibility(page, "visible");
    await expect(releaseRegion(page)).toBeVisible();
    expect(await isMarked(page)).toBe(true);

    // Next in-app navigation loads the target as a full document and keeps its query string.
    reply = { passthrough: true };
    const loadedForecast = page.waitForEvent("load");
    await page.getByLabel("Day", { exact: true }).fill("2026-11-12");
    await loadedForecast;

    expect(await isMarked(page)).toBe(false);
    expect(new URL(page.url()).pathname + new URL(page.url()).search).toBe(
        "/app/w/1/plants/11/forecast/?date=2026-11-12",
    );
    await expect(page.getByLabel("Day", { exact: true })).toHaveValue(
        "2026-11-12",
    );
    await expect(releaseRegion(page)).toBeHidden();

    // After loading the matching release, subsequent in-app navigation stays soft (no second reload).
    await markDocument(page);
    await page.getByRole("button", { name: "Production", exact: true }).click();
    await expect(
        page.getByRole("button", { name: /^Edit 08:00/ }),
    ).toBeVisible();
    expect(await isMarked(page)).toBe(true);

    // With unsaved input, navigation after a newer release still asks via the leave guard first.
    await page.getByRole("button", { name: /^Edit 08:00/ }).click();
    const input = page
        .locator(".production-row-editor")
        .getByRole("textbox")
        .first();
    await input.fill("0,5");

    reply = { build: NEW_BUILD };
    await setVisibility(page, "visible");
    await expect(releaseRegion(page)).toBeVisible();
    expect(await isMarked(page)).toBe(true);
    const productionUrl = page.url();

    const cancelled = new Promise<string>((resolve) =>
        page.once("dialog", (dialog) => {
            resolve(dialog.type());
            void dialog.dismiss();
        }),
    );
    await page.getByRole("button", { name: "Comparison", exact: true }).click();
    expect(await cancelled).toBe("beforeunload");
    expect(await isMarked(page)).toBe(true);
    expect(page.url()).toBe(productionUrl);
    await expect(input).toHaveValue("0,5");

    // Accepting the leave guard proceeds with the full document load to the intended address.
    reply = { passthrough: true };
    const accepted = new Promise<string>((resolve) =>
        page.once("dialog", (dialog) => {
            resolve(dialog.type());
            void dialog.accept();
        }),
    );
    const loadedComparison = page.waitForEvent("load");
    await page.getByRole("button", { name: "Comparison", exact: true }).click();
    expect(await accepted).toBe("beforeunload");
    await loadedComparison;
    expect(await isMarked(page)).toBe(false);
    expect(new URL(page.url()).pathname + new URL(page.url()).search).toBe(
        "/app/w/1/plants/11/production/?view=comparison",
    );
    await expect(
        page.getByRole("button", { name: "Comparison", exact: true }),
    ).toHaveAttribute("aria-current", "page");
    await expect(releaseRegion(page)).toBeHidden();
});

for (const language of ["en", "tr"] as const) {
    test(`notice is sticky on narrow screens without covering header controls, follows the skip link, places the action beside the message on wide screens, announces once and reloads on action (${language})`, async ({
        page,
    }) => {
        await page.setViewportSize({ width: 390, height: 844 });
        await signIn(page, { language });
        await serveDirectProduction(page, answers());
        let reply: VersionReply = { build: NEW_BUILD };
        const countRequests = await serveVersion(page, () => reply);

        await page.goto("/app/w/1/plants/11/production/");
        await expect(
            page.getByRole("heading", { level: 1, name: "East array" }),
        ).toBeVisible();
        await markDocument(page);
        await recordAnnouncements(page);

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

        // Skip link comes before the notice in document and tab order.
        const afterSkipLink = await notice.evaluate((element) => {
            const skip = document.querySelector(".skip-link");
            return (
                skip !== null &&
                Boolean(
                    skip.compareDocumentPosition(element) &
                    Node.DOCUMENT_POSITION_FOLLOWING,
                )
            );
        });
        expect(afterSkipLink).toBe(true);
        await page.keyboard.press("Tab");
        if (
            (await page.evaluate(() => document.activeElement?.tagName)) ===
            "NEXTJS-PORTAL"
        )
            await page.keyboard.press("Tab");
        await expect(page.locator(".skip-link")).toBeFocused();

        const editButton = page.getByRole("button", {
            name: language === "tr" ? /^08:00.*düzenle/i : /^Edit 08:00/,
        });
        await editButton.click();
        const input = page
            .locator(".production-row-editor")
            .getByRole("textbox")
            .first();
        await input.fill("0,5");
        await expect(input).toHaveValue("0,5");

        // Phone-first geometry at scroll 0: single line, no overflow, below header controls.
        await page.evaluate(() => window.scrollTo(0, 0));
        const narrowTop = await notice.evaluate((element) => {
            const text = element.querySelector("p")!;
            const button = element.querySelector("button")!;
            const textRect = text.getBoundingClientRect();
            const buttonRect = button.getBoundingClientRect();
            const barRect = element.getBoundingClientRect();
            const sidebar = document.querySelector(".sidebar");
            const sidebarBottom = sidebar
                ? sidebar.getBoundingClientRect().bottom
                : 0;
            const lineHeight = parseFloat(getComputedStyle(text).lineHeight);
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
                barTop: barRect.top,
                sidebarBottom,
                buttonHeight: buttonRect.height,
            };
        });
        expect(narrowTop.overflow).toBe(false);
        expect(narrowTop.textLines).toBe(1);
        expect(narrowTop.sameRow).toBe(true);
        expect(narrowTop.buttonHeight).toBeGreaterThanOrEqual(44);
        expect(narrowTop.barTop).toBeGreaterThanOrEqual(
            narrowTop.sidebarBottom - 1,
        );

        // Scrolling down on a narrow screen keeps the sticky notice visible at the top.
        const scrolled = await notice.evaluate((element) => {
            window.scrollTo(0, 400);
            const rect = element.getBoundingClientRect();
            return {
                scrollY: window.scrollY,
                top: rect.top,
                bottom: rect.bottom,
            };
        });
        expect(scrolled.scrollY).toBeGreaterThan(0);
        expect(Math.abs(scrolled.top)).toBeLessThanOrEqual(1);
        expect(scrolled.bottom).toBeGreaterThan(0);

        // Wide screen: action sits beside its message inside the content column.
        await page.setViewportSize({ width: 1280, height: 800 });
        await page.evaluate(() => window.scrollTo(0, 0));
        const wide = await notice.evaluate((element) => {
            const text = element.querySelector("p")!;
            const button = element.querySelector("button")!;
            const main = document.getElementById("main")!;
            const textRect = text.getBoundingClientRect();
            const buttonRect = button.getBoundingClientRect();
            const mainRect = main.getBoundingClientRect();
            const mainPaddingLeft = parseFloat(
                getComputedStyle(main).paddingLeft,
            );
            return {
                gap: buttonRect.left - textRect.right,
                contentLeft: mainRect.left + mainPaddingLeft,
                textLeft: textRect.left,
                buttonRight: buttonRect.right,
                contentRight: mainRect.right,
            };
        });
        expect(Math.abs(wide.textLeft - wide.contentLeft)).toBeLessThanOrEqual(
            2,
        );
        expect(wide.gap).toBeGreaterThanOrEqual(0);
        expect(wide.gap).toBeLessThanOrEqual(48);
        expect(wide.buttonRight).toBeLessThanOrEqual(wide.contentRight);

        // A further check while visible does not announce again.
        const before = countRequests();
        await setVisibility(page, "visible");
        await expect.poll(() => countRequests()).toBeGreaterThan(before);
        expect(await spokenMessages(page, expectedMessage)).toEqual([
            expectedMessage,
        ]);

        expect(await accessibilityViolations(page, ".release-notice")).toEqual(
            [],
        );

        reply = { passthrough: true };
        const loaded = page.waitForEvent("load");
        await action.click();
        await loaded;
        expect(await isMarked(page)).toBe(false);
        expect(page.url()).toBe(url);
        await expect(notice).toBeHidden();
    });
}

test("waits while a modal dialog is open, then shows and announces the notice once when the dialog closes", async ({
    page,
}) => {
    await signIn(page);
    const countRequests = await serveVersion(page, () => ({
        build: NEW_BUILD,
    }));

    await page.goto("/app/");
    await expect(page.getByRole("link", { name: /East array/ })).toBeVisible();
    await recordAnnouncements(page);

    await page
        .locator("aside.sidebar")
        .getByRole("combobox", { name: "Workspace", exact: true })
        .selectOption({ label: "+ New workspace" });
    const dialog = page.getByRole("dialog", { name: "New workspace" });
    await expect(dialog).toBeVisible();

    const before = countRequests();
    await setVisibility(page, "visible");
    await expect.poll(() => countRequests()).toBeGreaterThan(before);

    // While the modal dialog is open, the notice is neither shown nor announced, and never placed inside the dialog.
    await expect(releaseRegion(page)).toBeHidden();
    await expect(dialog.locator(".release-notice")).toHaveCount(0);
    expect(await spokenMessages(page, "A new version is ready.")).toEqual([]);

    // Closing the modal makes the notice appear, reachable by keyboard, and announced once.
    await dialog.getByRole("button", { name: "Cancel", exact: true }).click();
    await expect(dialog).toBeHidden();

    const notice = releaseRegion(page);
    await expect(notice).toBeVisible();
    const action = notice.getByRole("button", { name: "Reload", exact: true });
    await action.focus();
    await expect(action).toBeFocused();
    expect(await spokenMessages(page, "A new version is ready.")).toEqual([
        "A new version is ready.",
    ]);
});

test("aborts a hanging version check after ten seconds and supersedes an outstanding check on return to visibility", async ({
    page,
}) => {
    await signIn(page);
    const abortedUrls: string[] = [];
    page.on("requestfailed", (request) => {
        if (
            request.url().includes("/app/version/") &&
            request.failure()?.errorText === "net::ERR_ABORTED"
        )
            abortedUrls.push(request.url());
    });

    let requestNumber = 0;
    const held: { route: Route; release: () => void }[] = [];
    let nextMode: "hold-old" | "new" | "current" = "hold-old";

    await page.route("**/app/version/", async (route) => {
        requestNumber++;
        const mode = nextMode;
        if (mode === "hold-old") {
            let release!: () => void;
            const gate = new Promise<void>((resolve) => {
                release = resolve;
            });
            held.push({ route, release });
            await gate;
            try {
                await route.fallback();
            } catch {
                // Request was already aborted by superseding or timeout.
            }
            return;
        }
        if (mode === "new") {
            await route.fulfill({
                status: 200,
                headers: { "Cache-Control": "private, no-store" },
                json: { build: NEW_BUILD },
            });
            return;
        }
        await route.fallback();
    });

    await page.goto("/app/");
    await expect(page.getByRole("link", { name: /East array/ })).toBeVisible();
    await markDocument(page);

    // Request 1 starts from a visible poll and hangs on an old response.
    await page.clock.runFor(POLL_INTERVAL_MS);
    await expect.poll(() => requestNumber).toBe(1);

    // A newer release becomes available while Request 1 is still pending; returning to the tab supersedes it.
    await setVisibility(page, "hidden");
    nextMode = "new";
    await setVisibility(page, "visible");
    await expect.poll(() => requestNumber).toBe(2);
    await expect.poll(() => abortedUrls.length).toBe(1);
    await expect(releaseRegion(page)).toBeVisible();
    expect(await isMarked(page)).toBe(true);

    // Releasing the superseded old request cannot hide the notice.
    held.shift()?.release();
    await expect(releaseRegion(page)).toBeVisible();

    // Reset notice back to current build, then verify the 10-second timeout aborts a hanging check.
    nextMode = "current";
    await setVisibility(page, "visible");
    await expect.poll(() => requestNumber).toBe(3);
    await expect(releaseRegion(page)).toBeHidden();

    nextMode = "hold-old";
    await setVisibility(page, "visible");
    await expect.poll(() => requestNumber).toBe(4);
    await page.clock.runFor(REQUEST_TIMEOUT_MS);
    await expect.poll(() => abortedUrls.length).toBe(2);
    held.shift()?.release();

    // A subsequent poll is not wedged after the timeout and detects the newer release.
    nextMode = "new";
    await page.clock.runFor(POLL_INTERVAL_MS - REQUEST_TIMEOUT_MS);
    await expect.poll(() => requestNumber).toBe(5);
    await expect(releaseRegion(page)).toBeVisible();
});

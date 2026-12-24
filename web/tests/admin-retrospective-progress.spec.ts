import { readFile } from "node:fs/promises";
import { createServer } from "node:http";
import path from "node:path";
import { expect, test, type Page } from "./support/test";

const endpoint = "/admin/plants/7/retrospective/";
const selection = "?request=17&all=1&page=2&reason=missing_hours";
const progressQuery = "?request=17&reason=missing_hours&all=1&page=2";
const progressUrl = `${endpoint}progress/${progressQuery}`;

type State = "idle" | "open" | "finished";
type Sample = { heading: string; done: number; failed: number };
type ProgressAnswer =
    "open" | "finished" | "403" | "redirect" | "missing" | Sample[];

const htmlEntities: Record<string, string> = {
    "&": "&amp;",
    "<": "&lt;",
    ">": "&gt;",
    '"': "&quot;",
    "'": "&#39;",
};

function escapeHtmlAttribute(value: string): string {
    return value.replace(
        /[&<>"']/g,
        (character) => htmlEntities[character] ?? character,
    );
}

function fragment(
    state: State,
    summary: string,
    query: string,
    poll = 0,
    sample?: Sample,
) {
    const heading =
        sample?.heading ?? (state === "finished" ? "Finished" : "Calculating");
    const done = sample?.done ?? 1;
    const failed = sample?.failed ?? 0;
    return `<section data-retrospective-progress data-state="${state}"
        data-poll="${poll}"
        data-snapshot-time="${state === "finished" ? "11:31" : "11:30"} UTC"
        data-run-heading="${heading}" data-done="${done}" data-total="10" data-failed="${failed}"
        data-failures-announcement="Not calculated ${failed}"
        data-completion-announcement="Finished · Calculated 3 · Not calculated 0"
        data-progress-url="${escapeHtmlAttribute(`${endpoint}progress/${query}`)}">
        <h2 id="calculation-heading" tabindex="-1">${heading}</h2>
        <p data-retrospective-done>Done: ${done} of 10</p>
        <p data-progress-summary>${summary}</p>
        <p data-retrospective-activity>Now: 16 Sep 2026 · 09:50</p>
        <p data-retrospective-estimate>About 45 minutes left</p>
        ${
            state === "open"
                ? `
          <p hidden data-retrospective-reconnecting data-message="Last updated {time}. Reconnecting."></p>
          <p hidden data-retrospective-paused data-message="Updates paused. Last updated {time}."></p>
          <p hidden data-retrospective-stopped>Progress is not refreshing. <button type="button" data-retrospective-refresh>Refresh</button></p>
          <p hidden data-retrospective-proof>Confirm your identity to see progress.
            <a href="/admin/confirm/">Confirm identity</a>
          </p>
          <p hidden data-retrospective-session>Your session has ended.
            <a href="/admin/login/">Sign in</a>
          </p>
          <button type="button" hidden data-retrospective-pause data-pause-label="Pause updates" data-resume-label="Resume updates">Pause updates</button>
        `
                : ""
        }
        <a href="${endpoint}?request=17&amp;reason=too_few_members">Show 2 more date ranges</a>
        </section>`;
}

function preview(state: string, text: string) {
    return `<div data-retrospective-selection>
        <p><a href="?first_day=2026-04-04&amp;last_day=2026-11-30" data-retrospective-whole-period>Whole period (4 Apr 2026 – 30 Nov 2026)</a></p>
        <p id="calculation-size" role="status" data-retrospective-size data-selection-state="${state}">${text}</p>
    </div>`;
}

async function withCalculationPage(
    page: Page,
    state: State,
    answer: ProgressAnswer,
    run: (requests: string[], visits: string[]) => Promise<void>,
    query = selection,
    confirmation: "always" | "after" | "before" = "always",
    factor: "authenticator" | "passkey" = "authenticator",
) {
    const script = await readFile(
        path.resolve(
            "../src/pyracast/regions/static/pyracast/admin-retrospective.js",
        ),
    );
    const requests: string[] = [];
    const visits: string[] = [];
    const server = createServer((request, response) => {
        const url = new URL(request.url ?? "/", "http://127.0.0.1");
        response.setHeader("Content-Type", "text/html; charset=utf-8");
        if (url.pathname === "/admin-retrospective.js") {
            response.setHeader("Content-Type", "application/javascript");
            response.end(script);
        } else if (url.pathname === `${endpoint}progress/`) {
            requests.push(url.pathname + url.search);
            if (answer === "redirect") {
                response.writeHead(302, { Location: "/admin/login/" });
                response.end();
            } else if (answer === "403" || answer === "missing") {
                response.writeHead(answer === "403" ? 403 : 200);
                response.end("<h1>Confirm with your authenticator</h1>");
            } else {
                response.end(
                    fragment(
                        answer === "finished" ? "finished" : "open",
                        answer === "finished" ? "Calculated 3" : "Calculated 2",
                        url.search,
                        requests.length,
                        Array.isArray(answer)
                            ? answer[
                                  Math.min(requests.length, answer.length) - 1
                              ]
                            : undefined,
                    ),
                );
            }
        } else if (url.pathname === `${endpoint}preview/`) {
            requests.push(url.pathname + url.search);
            const day = url.searchParams.get("first_day");
            if (day === "2026-11-27") {
                response.writeHead(503);
                response.end();
            } else if (day === "2026-11-28") {
                response.end(
                    preview("saved", "All selected results are already saved."),
                );
            } else {
                response.end(
                    preview(
                        "work",
                        "To calculate: 3 · about 2 minutes; live work can extend this.",
                    ),
                );
            }
        } else if (url.pathname === endpoint) {
            visits.push(url.pathname + url.search);
            const pageAddress = escapeHtmlAttribute(url.pathname + url.search);
            const current =
                requests.length && answer === "finished" ? "finished" : state;
            const fragmentQuery = query ? progressQuery : "?request=17";
            const showConfirmation =
                confirmation === "always" ||
                confirmation === (current === "finished" ? "after" : "before");
            response.end(`<!doctype html><html lang="en"><title>Generation estimates for past days</title>
                <form class="language-switcher" action="/admin/language/" method="post" aria-label="Language">
                  <input type="hidden" name="next" data-console-language-next value="${pageAddress}">
                </form>
                <div class="notices" data-console-notices>
                    ${showConfirmation ? `<p class="notice notice--warning" role="status">Changes need a recent confirmation with your ${factor}. <a href="/admin/confirm/?next=old" data-console-confirm>Confirm with your ${factor}</a></p>` : ""}
                    ${factor === "authenticator" ? '<p class="notice" role="status" data-console-bridge>Protect the console with a passkey. <a href="/admin/passkeys/new/">Add a passkey</a></p>' : ""}
                </div>
                <p class="visually-hidden" role="status" data-retrospective-announcement data-recovered="Progress is updating again."></p>
                <main data-retrospective-content>
                ${fragment(current, "Calculated 1", fragmentQuery)}
                ${
                    current === "open"
                        ? ""
                        : `<form method="post" data-retrospective-form data-preview-url="${endpoint}preview/" data-max-units="1000">
                  <label>First day <input type="date" name="first_day" min="2026-04-04" max="2026-11-30" value="2026-11-30"></label>
                  <label>Last day <input type="date" name="last_day" min="2026-04-04" max="2026-11-30" value="2026-11-30"></label>
                  <dl class="facts facts--compact"><div><dt>Update time</dt><dd>Previous day, 08:40 plant time</dd></div></dl>
                  ${preview("work", "To calculate: 1")}
                  <button type="submit" aria-describedby="calculation-size">Start calculation</button>
                </form>`
                }
                </main><script src="/admin-retrospective.js" defer></script></html>`);
        } else {
            response.end("<h1>Sign in</h1>");
        }
    });
    await new Promise<void>((resolve) =>
        server.listen(0, "127.0.0.1", resolve),
    );
    const address = server.address();
    if (!address || typeof address === "string")
        throw new Error("Missing local HTTP test address");
    try {
        await page.goto(`http://127.0.0.1:${address.port}${endpoint}${query}`);
        await run(requests, visits);
    } finally {
        await new Promise<void>((resolve, reject) =>
            server.close((error) => (error ? reject(error) : resolve())),
        );
    }
}

test("open progress refreshes in place and keeps focus on the same result link", async ({
    page,
}) => {
    await withCalculationPage(page, "open", "open", async (requests) => {
        await page.evaluate(() =>
            Reflect.set(window, "calculationMarker", true),
        );
        const previous = page.getByRole("link", {
            name: "Show 2 more date ranges",
        });
        await previous.focus();
        await page.clock.runFor(10_000);
        await expect(page.locator("[data-progress-summary]")).toHaveText(
            "Calculated 2",
        );
        await expect(
            page.locator("[data-retrospective-announcement]"),
        ).toBeEmpty();
        await expect(previous).toBeFocused();
        expect(
            await page.evaluate(() => Reflect.get(window, "calculationMarker")),
        ).toBe(true);
        expect(requests).toEqual([progressUrl]);
    });
});

test("a bare address pins the open calculation through completion", async ({
    page,
}) => {
    await withCalculationPage(
        page,
        "open",
        "finished",
        async (requests, visits) => {
            const pinned = `${endpoint}?request=17`;
            await expect(page).toHaveURL(new URL(pinned, page.url()).href);
            await expect(page.locator("[data-retrospective-form]")).toHaveCount(
                0,
            );
            await page.clock.runFor(10_000);
            await expect(
                page.locator("[data-retrospective-form]"),
            ).toBeVisible();
            await expect(
                page.locator("[data-retrospective-progress]"),
            ).toHaveAttribute("data-state", "finished");
            await page.evaluate(() =>
                window.dispatchEvent(new Event("online")),
            );
            await page.clock.runFor(30_000);
            expect(requests).toEqual([`${endpoint}progress/?request=17`]);
            expect(visits).toEqual([endpoint, pinned]);
        },
        "",
    );
});

test("pinning an open request updates both return addresses", async ({
    page,
}) => {
    await withCalculationPage(
        page,
        "open",
        "open",
        async () => {
            const pinned = `${endpoint}?request=17`;
            await expect(
                page.locator("[data-console-language-next]"),
            ).toHaveValue(pinned);
            const confirmation = page.getByRole("link", {
                name: "Confirm with your authenticator",
            });
            await expect(confirmation).toHaveJSProperty(
                "href",
                new URL(
                    `/admin/confirm/?next=${encodeURIComponent(pinned)}`,
                    page.url(),
                ).href,
            );
        },
        "",
    );
});

test("a progress milestone is announced once while ordinary updates are silent", async ({
    page,
}) => {
    await withCalculationPage(
        page,
        "open",
        [{ heading: "Calculating", done: 3, failed: 0 }],
        async (requests) => {
            const announcement = page.locator(
                "[data-retrospective-announcement]",
            );
            await announcement.evaluate((region: HTMLElement) => {
                let writes = 0;
                const observer = new MutationObserver((records) => {
                    writes += records.length;
                    region.dataset.writes = String(writes);
                });
                observer.observe(region, {
                    childList: true,
                    characterData: true,
                    subtree: true,
                });
            });
            const panel = page.locator("[data-retrospective-progress]");
            await page.clock.runFor(10_000);
            await expect(panel).toHaveAttribute("data-poll", "1");
            await expect(announcement).toHaveText("Done: 3 of 10");
            await expect(announcement).toHaveAttribute("data-writes", "1");
            await page.clock.runFor(10_000);
            await expect(panel).toHaveAttribute("data-poll", "2");
            expect(await announcement.getAttribute("data-writes")).toBe("1");
            expect(requests).toEqual([progressUrl, progressUrl]);
        },
    );
});

test("a response without a snapshot preserves the counts and starts reconnecting", async ({
    page,
}) => {
    await withCalculationPage(page, "open", "missing", async (requests) => {
        await page.clock.runFor(10_000);
        await expect(
            page.locator("[data-retrospective-reconnecting]"),
        ).toHaveText("Last updated 11:30 UTC. Reconnecting.");
        await expect(page.locator("[data-progress-summary]")).toHaveText(
            "Calculated 1",
        );
        expect(requests).toEqual([progressUrl]);
    });
});

for (const state of ["idle", "finished"] as const) {
    test(`${state} results send no progress requests`, async ({ page }) => {
        await withCalculationPage(page, state, "open", async (requests) => {
            await page.clock.runFor(30_000);
            expect(requests).toEqual([]);
        });
    });
}

test("choosing dates updates the address and the whole period link", async ({
    page,
}) => {
    await withCalculationPage(page, "idle", "open", async () => {
        await expect(
            page.getByText("Previous day, 08:40 plant time"),
        ).toBeVisible();
        await expect(page.getByRole("checkbox")).toHaveCount(0);
        await page.getByLabel("First day").fill("2026-11-23");
        const afterDateChange = new URL(page.url());
        await expect(page.locator("[data-console-language-next]")).toHaveValue(
            afterDateChange.pathname + afterDateChange.search,
        );
        await page.getByLabel("Last day").fill("2026-11-29");
        const currentAddress = new URL(page.url());
        await expect(page.locator("[data-console-language-next]")).toHaveValue(
            currentAddress.pathname + currentAddress.search,
        );
        const current = new URL(page.url()).searchParams;
        expect([...current.entries()].sort()).toEqual([
            ["all", "1"],
            ["first_day", "2026-11-23"],
            ["last_day", "2026-11-29"],
            ["page", "2"],
            ["reason", "missing_hours"],
            ["request", "17"],
        ]);
        const whole = page.getByRole("link", { name: "Whole period" });
        const link = new URL(
            await whole.evaluate((anchor: HTMLAnchorElement) => anchor.href),
        );
        expect(link.searchParams.get("first_day")).toBe("2026-04-04");
        expect(link.searchParams.get("last_day")).toBe("2026-11-30");
        expect(link.searchParams.has("times")).toBe(false);
        const confirmation = page.getByRole("link", {
            name: "Confirm with your authenticator",
        });
        const confirmUrl = new URL(
            await confirmation.evaluate(
                (anchor: HTMLAnchorElement) => anchor.href,
            ),
        );
        expect(confirmUrl.searchParams.get("next")).toBe(
            endpoint + new URL(page.url()).search,
        );
    });
});

test("the start button disables as soon as the form is submitted", async ({
    page,
}) => {
    await withCalculationPage(page, "idle", "open", async () => {
        await page.locator("[data-retrospective-form]").evaluate((form) => {
            form.addEventListener("submit", (event) => event.preventDefault(), {
                once: true,
            });
        });
        const submit = page.getByRole("button", { name: "Start calculation" });
        await submit.click();
        await expect(submit).toBeDisabled();
        await page.evaluate(() => window.dispatchEvent(new Event("pageshow")));
        await expect(submit).toBeEnabled();
    });
});

test("completion replaces the results and form in the current document", async ({
    page,
}) => {
    await withCalculationPage(
        page,
        "open",
        "finished",
        async (requests, visits) => {
            await page.evaluate(() =>
                Reflect.set(window, "calculationMarker", true),
            );
            const previous = page.getByRole("link", {
                name: "Show 2 more date ranges",
            });
            await previous.focus();
            await page.clock.runFor(10_000);
            await expect(
                page.locator("[data-retrospective-form]"),
            ).toBeVisible();
            expect(
                await page.evaluate(() =>
                    Reflect.get(window, "calculationMarker"),
                ),
            ).toBe(true);
            await expect(previous).toBeFocused();
            await expect(
                page.locator("[data-retrospective-announcement]"),
            ).toHaveText("Finished · Calculated 3 · Not calculated 0");
            await page.clock.runFor(30_000);
            expect(requests).toEqual([progressUrl]);
            expect(visits).toEqual([
                endpoint + selection,
                endpoint + selection,
            ]);
        },
    );
});

test("completion retries a failed page read with a fresh backoff", async ({
    page,
}) => {
    let fragmentReads = 0;
    let completionReads = 0;
    await page.route(`**${endpoint}**`, async (route) => {
        const request = route.request();
        if (request.isNavigationRequest()) return route.continue();
        const url = new URL(request.url());
        if (url.pathname.endsWith("/progress/")) {
            fragmentReads++;
            return fragmentReads === 1
                ? route.fulfill({ status: 503 })
                : route.continue();
        }
        completionReads++;
        return completionReads === 1
            ? route.fulfill({ status: 503 })
            : route.continue();
    });
    await withCalculationPage(page, "open", "finished", async () => {
        await page.evaluate(() =>
            Reflect.set(window, "calculationMarker", true),
        );
        const reconnecting = page.locator("[data-retrospective-reconnecting]");
        await page.clock.runFor(10_000);
        await expect(reconnecting).toBeVisible();
        await page.clock.runFor(20_000);
        await expect.poll(() => completionReads).toBe(1);
        await expect(reconnecting).toHaveText(
            "Last updated 11:31 UTC. Reconnecting.",
        );
        await page.clock.runFor(20_000);
        await expect(page.locator("[data-retrospective-form]")).toBeVisible();
        await expect(
            page.locator("[data-retrospective-announcement]"),
        ).toHaveText("Finished · Calculated 3 · Not calculated 0");
        expect(
            await page.evaluate(() => Reflect.get(window, "calculationMarker")),
        ).toBe(true);
        expect(fragmentReads).toBe(2);
        expect(completionReads).toBe(2);
    });
});

for (const factor of ["authenticator", "passkey"] as const) {
    test(`completion shows the fetched ${factor} notice with the current return address`, async ({
        page,
    }) => {
        await withCalculationPage(
            page,
            "open",
            "finished",
            async () => {
                const confirmation = page.getByRole("link", {
                    name: `Confirm with your ${factor}`,
                    exact: true,
                });
                const notice = page
                    .getByRole("status")
                    .filter({ has: confirmation });
                await expect(confirmation).toHaveCount(0);
                await page.clock.runFor(10_000);
                await expect(
                    page.getByRole("button", { name: "Start calculation" }),
                ).toBeVisible();
                await expect(notice).toBeVisible();
                await expect(notice).toHaveText(
                    `Changes need a recent confirmation with your ${factor}. Confirm with your ${factor}`,
                );
                await expect(confirmation).toBeVisible();
                const currentAddress = new URL(
                    endpoint + selection,
                    page.url(),
                );
                const target = new URL("/admin/confirm/", currentAddress);
                target.searchParams.set("next", endpoint + selection);
                await expect(page).toHaveURL(currentAddress.href);
                await expect(confirmation).toHaveJSProperty(
                    "href",
                    target.href,
                );

                const addPasskey = page.getByRole("link", {
                    name: "Add a passkey",
                });
                if (factor === "authenticator") {
                    await confirmation.focus();
                    await page.keyboard.press("Tab");
                    await expect(addPasskey).toBeFocused();
                } else {
                    await expect(addPasskey).toHaveCount(0);
                }
            },
            selection,
            "after",
            factor,
        );
    });
}

test("completion removes a superseded notice and keeps focus in the results", async ({
    page,
}) => {
    await withCalculationPage(
        page,
        "open",
        "finished",
        async () => {
            const confirmation = page.getByRole("link", {
                name: "Confirm with your authenticator",
            });
            await confirmation.focus();
            await page.clock.runFor(10_000);
            await expect(confirmation).toHaveCount(0);
            await expect(
                page.getByRole("heading", { name: "Finished" }),
            ).toBeFocused();
        },
        selection,
        "before",
    );
});

for (const width of [390, 1280]) {
    test(`calculation controls and panels have room at ${width}px`, async ({
        page,
    }) => {
        await page.setViewportSize({ width, height: 844 });
        await page.setContent(`
            <main class="retrospective">
                <section class="panel"><button class="text-link" type="button" data-retrospective-pause>Pause updates</button></section>
                <p class="retrospective-results-toggle"><a class="btn btn--quiet" href="#">All results (2)</a></p>
                <section class="panel retrospective-history">
                    <h2>Other calculations</h2>
                    <ul class="rows"><li class="row row--block">11 Oct 2026 · 09:50</li></ul>
                </section>
            </main>
        `);
        await page.addStyleTag({
            path: "../src/pyracast/regions/static/pyracast/admin-workspace.css",
        });
        const pause = page.getByRole("button", { name: "Pause updates" });
        const toggle = page.locator(".retrospective-results-toggle");
        const history = page.getByRole("heading", {
            name: "Other calculations",
        });
        const panel = page.locator(".panel").first();
        const normalGap = await panel.evaluate(
            (element) => getComputedStyle(element).marginBottom,
        );
        await expect(toggle).toHaveCSS("margin-bottom", normalGap);
        await expect(history).toHaveCSS("margin-bottom", "16px");
        await expect(pause).toHaveCSS("min-height", "44px");
        await expect(pause).toHaveCSS("background-color", "rgba(0, 0, 0, 0)");
        await expect(pause).toHaveCSS("text-decoration-line", "underline");
    });
}

test("the administrator can pause updates and resume immediately", async ({
    page,
}) => {
    await withCalculationPage(page, "open", "open", async (requests) => {
        await expect(
            page.getByRole("button", { name: "Pause updates" }),
        ).toBeVisible();
        await page.getByRole("button", { name: "Pause updates" }).click();
        await expect(
            page.getByText("Updates paused. Last updated 11:30 UTC."),
        ).toBeVisible();
        await expect(page.getByText("Now: 16 Sep 2026 · 09:50")).toBeHidden();
        await expect(page.getByText("About 45 minutes left")).toBeHidden();
        await expect(
            page.locator("[data-retrospective-announcement]"),
        ).toBeEmpty();
        await page.clock.runFor(30_000);
        expect(requests).toEqual([]);
        const resume = page.getByRole("button", { name: "Resume updates" });
        await resume.click();
        await expect(
            page.locator("[data-retrospective-progress]"),
        ).toHaveAttribute("data-poll", "1");
        await expect(
            page.getByRole("button", { name: "Pause updates" }),
        ).toBeFocused();
        await expect(
            page.getByText("Updates paused. Last updated 11:30 UTC."),
        ).toBeHidden();
        await expect(page.getByText("Now: 16 Sep 2026 · 09:50")).toBeVisible();
        await expect(page.getByText("About 45 minutes left")).toBeVisible();
        expect(requests).toEqual([progressUrl]);
    });
});

test("pausing while reconnecting shows the last update until the viewer resumes", async ({
    page,
}) => {
    await withCalculationPage(page, "open", "missing", async (requests) => {
        await page.clock.runFor(10_000);
        const reconnecting = page.locator("[data-retrospective-reconnecting]");
        const announcement = page.locator("[data-retrospective-announcement]");
        await expect(reconnecting).toBeVisible();
        const lost = await announcement.textContent();
        await page.getByRole("button", { name: "Pause updates" }).click();
        await expect(
            page.getByText("Updates paused. Last updated 11:30 UTC."),
        ).toBeVisible();
        await expect(reconnecting).toBeHidden();
        expect(await announcement.textContent()).toBe(lost);
        await page.clock.runFor(20_000);
        expect(requests).toEqual([progressUrl]);
        await page.getByRole("button", { name: "Resume updates" }).click();
        await expect(reconnecting).toBeVisible();
        await expect.poll(() => requests).toEqual([progressUrl, progressUrl]);
    });
});

test("a network failure preserves the counts and retries at increasing intervals", async ({
    page,
}) => {
    await page.clock.pauseAt(await page.evaluate(() => Date.now() + 1000));
    await page.addInitScript(() => {
        let attempts = 0;
        const fetch = window.fetch.bind(window);
        window.fetch = (input, init) => {
            const url =
                typeof input === "string"
                    ? input
                    : input instanceof URL
                      ? input.href
                      : input.url;
            if (!url.includes("/progress/")) return fetch(input, init);
            document.documentElement.dataset.attempts = String(++attempts);
            return attempts <= 4
                ? Promise.reject(new TypeError("Connection lost"))
                : fetch(input, init);
        };
    });
    await withCalculationPage(page, "open", "open", async () => {
        const documentRoot = page.locator("html");
        await page.getByRole("button", { name: "Pause updates" }).focus();
        await page.clock.runFor(10_000);
        await expect(
            page.locator("[data-retrospective-reconnecting]"),
        ).toBeVisible();
        await expect(page.getByText("Now: 16 Sep 2026 · 09:50")).toBeHidden();
        await expect(page.getByText("About 45 minutes left")).toBeHidden();
        await expect(page.locator("[data-progress-summary]")).toHaveText(
            "Calculated 1",
        );
        for (const [index, delay] of [20_000, 40_000, 80_000].entries()) {
            await page.clock.runFor(delay - 1);
            await expect(documentRoot).toHaveAttribute(
                "data-attempts",
                String(index + 1),
            );
            await page.clock.runFor(1);
            await expect(documentRoot).toHaveAttribute(
                "data-attempts",
                String(index + 2),
            );
        }
        await expect(
            page.locator("[data-retrospective-stopped]"),
        ).toBeVisible();
        await expect(
            page.locator("[data-retrospective-announcement]"),
        ).toHaveText("Progress is not refreshing.");
        const refresh = page.getByRole("button", {
            name: "Refresh",
            exact: true,
        });
        await expect(refresh).toBeFocused();
        await refresh.click();
        await expect(documentRoot).toHaveAttribute("data-attempts", "5");
        await expect(page.locator("[data-progress-summary]")).toHaveText(
            "Calculated 2",
        );
        await expect(
            page.locator("[data-retrospective-announcement]"),
        ).toHaveText("Progress is updating again.");
    });
});

for (const [answer, label, destination] of [
    ["403", "Confirm identity", "/admin/confirm/"],
    ["redirect", "Sign in", "/admin/login/"],
] as const) {
    test(`the access stop offers ${label} and preserves the return address`, async ({
        page,
    }) => {
        await withCalculationPage(page, "open", answer, async (requests) => {
            await page.getByRole("button", { name: "Pause updates" }).focus();
            await page.clock.runFor(10_000);
            const link = page.getByRole("link", { name: label, exact: true });
            await expect(link).toBeVisible();
            await expect(link).toBeFocused();
            const address = new URL(
                await link.evaluate((anchor: HTMLAnchorElement) => anchor.href),
            );
            expect(address.pathname).toBe(destination);
            expect(address.searchParams.get("next")).toBe(endpoint + selection);
            await page.evaluate(() =>
                window.dispatchEvent(new Event("online")),
            );
            await page.clock.runFor(160_000);
            expect(requests).toEqual([progressUrl]);
        });
    });
}

test("a refresh that needs confirmation moves focus to the confirmation link", async ({
    page,
}) => {
    await page.addInitScript(() => {
        let attempts = 0;
        window.fetch = () =>
            Promise.resolve(
                new Response("", { status: ++attempts <= 4 ? 503 : 403 }),
            );
    });
    await withCalculationPage(page, "open", "open", async () => {
        await page.clock.runFor(150_000);
        const refresh = page.getByRole("button", {
            name: "Refresh",
            exact: true,
        });
        await refresh.click();
        await expect(
            page.getByRole("link", { name: "Confirm identity", exact: true }),
        ).toBeFocused();
    });
});

test("a hidden tab makes no requests and refreshes once when visible", async ({
    page,
}) => {
    await withCalculationPage(page, "open", "open", async (requests) => {
        const visibility = (hidden: boolean) =>
            page.evaluate((value) => {
                Reflect.defineProperty(document, "hidden", {
                    value,
                    configurable: true,
                });
                document.dispatchEvent(new Event("visibilitychange"));
            }, hidden);
        await visibility(true);
        await page.clock.runFor(10_000);
        const current = page.locator("[data-retrospective-progress]");
        await expect(current).toHaveAttribute("data-poll", "0");
        expect(requests).toEqual([]);
        await visibility(false);
        await expect(current).toHaveAttribute("data-poll", "1");
        expect(requests).toEqual([progressUrl]);
    });
});

test("the read-only preview updates the selection size and hides a start with no work", async ({
    page,
}) => {
    await withCalculationPage(page, "idle", "open", async (requests) => {
        const first = page.getByLabel("First day");
        const start = page.getByRole("button", { name: "Start calculation" });
        const size = page.locator("[data-retrospective-size]");
        await first.fill("2026-11-28");
        await expect(size).toHaveText(
            "All selected results are already saved.",
        );
        await expect(start).toBeHidden();
        const [previewRequest] = requests;
        if (!previewRequest)
            throw new Error("Expected a selection preview request");
        const preview = new URL(previewRequest, page.url());
        expect(preview.pathname).toBe(`${endpoint}preview/`);
        expect(preview.searchParams.get("first_day")).toBe("2026-11-28");
        expect(preview.searchParams.has("times")).toBe(false);
        await first.fill("2026-11-27");
        await expect(size).toBeEmpty();
        await expect(start).toBeVisible();
        await expect(start).toBeEnabled();
        await first.fill("2026-11-29");
        await expect(size).toContainText("To calculate: 3");
        await expect(start).toHaveAccessibleDescription(
            "To calculate: 3 · about 2 minutes; live work can extend this.",
        );
    });
});

test("a pending preview clears the size, prevents a start and updates the same status", async ({
    page,
}) => {
    const pending = Promise.withResolvers<void>();
    await page.route(`**${endpoint}preview/**`, async (route) => {
        await pending.promise;
        await route.continue();
    });
    await withCalculationPage(page, "idle", "open", async () => {
        try {
            const first = page.getByLabel("First day");
            const size = page.locator("#calculation-size");
            const start = page.getByRole("button", {
                name: "Start calculation",
            });
            await size.evaluate((element) =>
                Reflect.set(window, "initialSize", element),
            );
            await start.evaluate((element) => {
                element.closest("form")?.addEventListener("submit", (event) => {
                    event.preventDefault();
                    Reflect.set(window, "submitted", true);
                });
            });
            await first.fill("2026-11-29");
            await expect(size).toBeEmpty();
            await expect(start).toBeDisabled();
            await start.evaluate((button: HTMLButtonElement) => button.click());
            expect(
                await page.evaluate(() => Reflect.get(window, "submitted")),
            ).toBeUndefined();
            pending.resolve();
            await expect(size).toContainText("To calculate: 3");
            await expect(start).toBeEnabled();
            await expect(first).toBeFocused();
            await expect(size).toHaveAttribute("role", "status");
            expect(
                await size.evaluate(
                    (element) => element === Reflect.get(window, "initialSize"),
                ),
            ).toBe(true);
        } finally {
            pending.resolve();
        }
    });
});

test("two consecutive readings announce a state and rising failures are coalesced", async ({
    page,
}) => {
    const samples = [
        { heading: "Paused", done: 1, failed: 1 },
        { heading: "Paused", done: 2, failed: 2 },
        { heading: "Paused", done: 2, failed: 3 },
        { heading: "Calculating", done: 5, failed: 4 },
        { heading: "Calculating", done: 8, failed: 4 },
    ];
    await withCalculationPage(page, "open", samples, async () => {
        const snapshot = page.locator("[data-retrospective-progress]");
        const announcement = page.locator("[data-retrospective-announcement]");
        await page.clock.runFor(10_000);
        await expect(snapshot).toHaveAttribute("data-poll", "1");
        await expect(announcement).toHaveText("Not calculated 1");
        await page.clock.runFor(10_000);
        await expect(snapshot).toHaveAttribute("data-poll", "2");
        await expect(announcement).toHaveText("Paused");
        await page.clock.fastForward(300_000);
        await expect(snapshot).toHaveAttribute("data-poll", "3");
        await expect(announcement).toHaveText("Not calculated 3");
        await page.clock.runFor(10_000);
        await expect(snapshot).toHaveAttribute("data-poll", "4");
        await expect(announcement).toHaveText("Done: 5 of 10");
        await page.clock.runFor(10_000);
        await expect(snapshot).toHaveAttribute("data-poll", "5");
        await expect(announcement).toHaveText("Calculating · Done: 8 of 10");
    });
});

test("returning to a tab cancels the stale request and keeps a single current request", async ({
    page,
}) => {
    await page.addInitScript(() => {
        const fetch = window.fetch.bind(window);
        let first = true;
        window.fetch = (resource, options) => {
            if (!first) return fetch(resource, options);
            first = false;
            document.documentElement.dataset.inFlight = "true";
            return new Promise<Response>((_resolve, reject) => {
                options?.signal?.addEventListener(
                    "abort",
                    () => {
                        document.documentElement.dataset.inFlight = "false";
                        reject(
                            new DOMException("Refresh cancelled", "AbortError"),
                        );
                    },
                    { once: true },
                );
            });
        };
    });
    await withCalculationPage(page, "open", "open", async (requests) => {
        await page.clock.runFor(10_000);
        const root = page.locator("html");
        await expect(root).toHaveAttribute("data-in-flight", "true");
        await page.evaluate(() => {
            for (const hidden of [true, false]) {
                Reflect.defineProperty(document, "hidden", {
                    value: hidden,
                    configurable: true,
                });
                document.dispatchEvent(new Event("visibilitychange"));
            }
        });
        await expect(root).toHaveAttribute("data-in-flight", "false");
        await expect(
            page.locator("[data-retrospective-progress]"),
        ).toHaveAttribute("data-poll", "1");
        await expect(
            page.locator("[data-retrospective-announcement]"),
        ).toBeEmpty();
        expect(requests).toEqual([progressUrl]);
    });
});

test("an online event immediately recovers a failed refresh", async ({
    page,
}) => {
    await page.addInitScript(() => {
        const fetch = window.fetch.bind(window);
        let first = true;
        window.fetch = (resource, options) => {
            if (!first) return fetch(resource, options);
            first = false;
            return Promise.resolve(new Response("", { status: 503 }));
        };
    });
    await withCalculationPage(page, "open", "open", async (requests) => {
        await page.clock.runFor(10_000);
        await expect(
            page.locator("[data-retrospective-reconnecting]"),
        ).toBeVisible();
        await page.evaluate(() => window.dispatchEvent(new Event("online")));
        await expect(
            page.locator("[data-retrospective-progress]"),
        ).toHaveAttribute("data-poll", "1");
        await expect(
            page.locator("[data-retrospective-announcement]"),
        ).toHaveText("Progress is updating again.");
        expect(requests).toEqual([progressUrl]);
    });
});
// trial

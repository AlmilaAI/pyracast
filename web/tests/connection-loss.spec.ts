import type { Route } from "@playwright/test";
import { expect, test, type Page } from "./support/test";
import { errorBody } from "./support/errors";
import {
    activeOutage,
    focusWindow,
    loseConnection,
    now,
    openPlant,
    serveOutages,
    serveProduction,
    signIn,
    effectChoice,
    writeTitle,
} from "./support/plant-screens";

test.use({ timezoneId: "Europe/Istanbul" });

const refreshFailed = (page: Page) =>
    page
        .getByRole("alert")
        .filter({ hasText: "Could not refresh. Last loaded:" });

function outageSection(page: Page) {
    return page.locator("section", {
        has: page.getByRole("heading", { name: "Outages", exact: true }),
    });
}

const outage = (page: Page) =>
    page.getByRole("heading", { name: "Inverter disconnected" });

const answerBusy = (route: Route) =>
    route.fulfill({
        status: 503,
        json: errorBody("busy", "Service is busy."),
    });

async function failFirstRead(page: Page, url: string) {
    let failed = false;
    await page.route(url, (route) => {
        if (route.request().method() !== "GET" || failed)
            return route.fallback();
        failed = true;
        return answerBusy(route);
    });
}

async function retryFailedRead(page: Page, recover?: () => Promise<void>) {
    const failure = page
        .getByRole("alert")
        .filter({ hasText: "Service is busy." });
    await expect(failure).toBeVisible();
    await recover?.();
    await failure
        .getByRole("button", { name: "Try again", exact: true })
        .click();
    await expect(failure).toHaveCount(0);
}

const savedProductionFailed = (page: Page) =>
    page
        .getByRole("alert")
        .filter({ hasText: "Actual production could not be refreshed." });

test("after the connection drops, the production screen and the shell say so at their own polls, and the online event reads again", async ({
    page,
}) => {
    await page.clock.install({ time: now });
    await signIn(page);
    await serveProduction(page, [{ can_edit: true }]);
    await openPlant(page, "Production");
    await expect(
        page.getByRole("button", { name: /^Edit 08:00/ }),
    ).toBeVisible();
    const reconnect = await loseConnection(page);
    const production = savedProductionFailed(page);
    await page.clock.runFor(120_000);
    await expect(refreshFailed(page).first()).toContainText(
        "Pyracast could not be reached.",
    );
    await expect(production).toHaveCount(0);
    await page.clock.runFor(180_000);
    await expect(production).toContainText("Pyracast could not be reached.");
    await reconnect();
    await expect(refreshFailed(page)).toHaveCount(0);
    await expect(production).toHaveCount(0);
});

test("an open production editor keeps the value typed before the connection dropped through the shell's failed poll and the reconnection", async ({
    page,
}) => {
    await page.clock.install({ time: now });
    await signIn(page);
    await serveProduction(page, [{ can_edit: true }]);
    await openPlant(page, "Production");
    await page.getByRole("button", { name: /^Edit 08:00/ }).click();
    const value = page
        .locator(".production-row-editor")
        .getByRole("textbox")
        .first();
    await value.fill("0,5");
    const reconnect = await loseConnection(page);
    await page.clock.runFor(120_000);
    await expect(refreshFailed(page).first()).toContainText(
        "Pyracast could not be reached.",
    );
    await expect(value).toHaveValue("0,5");
    await reconnect();
    await expect(refreshFailed(page)).toHaveCount(0);
    await expect(savedProductionFailed(page)).toHaveCount(0);
    await expect(value).toHaveValue("0,5");
});

test("without a poll the outage list reports a dropped connection at focus and on Retry, and an open outage form keeps what was typed", async ({
    page,
}) => {
    await page.clock.install({ time: now });
    await signIn(page);
    await serveOutages(page, [activeOutage]);
    let outageReads = 0;
    page.on("request", (request) => {
        if (request.url().endsWith("/plants/21/outages/")) outageReads++;
    });
    await openPlant(page, "Outages");
    await expect(outage(page)).toBeVisible();
    await page
        .getByRole("button", { name: "Report outage", exact: true })
        .click();
    await effectChoice(page, "plant_stopped").check();
    await writeTitle(page, "Grid fault");
    const reconnect = await loseConnection(page);
    const notice = outageSection(page)
        .getByRole("alert")
        .filter({ hasText: "Could not refresh" });
    await page.clock.runFor(5 * 60_000);
    await expect(notice).toHaveCount(0);
    const lost = page.waitForEvent("requestfailed", (request) =>
        request.url().endsWith("/plants/21/outages/"),
    );
    await focusWindow(page);
    await lost;
    await expect(page.getByLabel("Title")).toHaveValue("Grid fault");
    await page.getByRole("button", { name: "Close", exact: true }).click();
    await expect(notice).toContainText("Pyracast could not be reached.");
    const reads = outageReads;
    const failed = page.waitForEvent("requestfailed", (request) =>
        request.url().endsWith("/plants/21/outages/"),
    );
    await notice
        .getByRole("button", { name: "Try again", exact: true })
        .click();
    await failed;
    expect(outageReads).toBe(reads + 1);
    await expect(notice).toBeVisible();
    await reconnect();
    await expect(notice).toHaveCount(0);
});

test("plants hidden by a refusal stay hidden through a later lost read until a read succeeds", async ({
    page,
}) => {
    await page.clock.install({ time: now });
    await signIn(page);
    let outcome: "ok" | "denied" | "lost" = "ok";
    await page.route("**/api/tenants/1/sites/", (route) =>
        outcome === "denied"
            ? route.fulfill({
                  status: 403,
                  json: errorBody(
                      "membership_required",
                      "You are not a member of this workspace.",
                  ),
              })
            : outcome === "lost"
              ? route.abort("internetdisconnected")
              : route.fallback(),
    );
    await page.goto("/app/");
    const card = page.getByRole("link", { name: /East array/ });
    await expect(card).toBeVisible();
    outcome = "denied";
    await page.clock.runFor(120_000);
    const denial = page
        .getByRole("alert")
        .filter({ hasText: "You are not a member of this workspace." });
    await expect(denial).toBeVisible();
    await expect(card).toHaveCount(0);
    const retry = page
        .getByRole("region", { name: "Plants" })
        .getByRole("button", { name: "Try again", exact: true });
    outcome = "lost";
    await retry.click();
    const lost = page
        .getByRole("alert")
        .filter({ hasText: "Pyracast could not be reached." });
    await expect(lost).toBeVisible();
    await expect(card).toHaveCount(0);
    outcome = "ok";
    await retry.click();
    await expect(card).toBeVisible();
    await expect(lost).toHaveCount(0);
});

test("a Retry while a focus read runs sends no second request, and that read's refusal removes the outages", async ({
    page,
}) => {
    await page.clock.install({ time: now });
    await signIn(page);
    await serveOutages(page, [activeOutage]);
    let answer: "rows" | "busy" | "held" = "rows";
    let reads = 0;
    const reached = Promise.withResolvers<void>();
    const release = Promise.withResolvers<void>();
    await page.route("**/plants/21/outages/", async (route) => {
        if (route.request().method() !== "GET") return route.fallback();
        reads++;
        if (answer === "busy")
            return route.fulfill({
                status: 503,
                json: errorBody("busy", "Service is busy."),
            });
        if (answer === "rows") return route.fallback();
        reached.resolve();
        await release.promise;
        return route.fulfill({
            status: 403,
            json: errorBody(
                "permission_denied",
                "You cannot read this plant's outages.",
            ),
        });
    });
    await openPlant(page, "Outages");
    await expect(outage(page)).toBeVisible();
    answer = "busy";
    await page.clock.runFor(5_000);
    await focusWindow(page);
    const notice = outageSection(page)
        .getByRole("alert")
        .filter({ hasText: "Could not refresh" });
    await expect(notice).toContainText("Service is busy.");
    answer = "held";
    await focusWindow(page);
    await reached.promise;
    const sent = reads;
    await notice
        .getByRole("button", { name: "Try again", exact: true })
        .click();
    release.resolve();
    await expect(
        outageSection(page)
            .getByRole("alert")
            .filter({ hasText: "You cannot read this plant's outages." }),
    ).toBeVisible();
    await expect(outage(page)).toHaveCount(0);
    await expect(notice).toHaveCount(0);
    expect(reads).toBe(sent);
});

async function watchPlantCards(page: Page) {
    await page.evaluate(() => {
        const shown = () =>
            [...document.querySelectorAll("button")].some((button) =>
                button.textContent?.includes("East array"),
            );
        const state = window as unknown as { plantCardShown: boolean };
        state.plantCardShown = shown();
        new MutationObserver(() => {
            if (shown()) state.plantCardShown = true;
        }).observe(document.body, {
            childList: true,
            subtree: true,
            characterData: true,
        });
    });
    return () =>
        page.evaluate(
            () =>
                (window as unknown as { plantCardShown: boolean })
                    .plantCardShown,
        );
}

test("plants refused in one language are not shown again from another language's earlier read", async ({
    page,
}) => {
    const session = await signIn(page, { language: "tr" });
    const reached = Promise.withResolvers<void>();
    const release = Promise.withResolvers<void>();
    let refused = false;
    await page.route("**/api/tenants/1/sites/", async (route) => {
        if (session.language() === "en") refused = true;
        else if (refused) {
            reached.resolve();
            await release.promise;
            return route.fulfill({
                status: 403,
                json: errorBody(
                    "membership_required",
                    "Bu çalışma alanının üyesi değilsiniz.",
                ),
            });
        } else return route.fallback();
        return route.fulfill({
            status: 403,
            json: errorBody(
                "membership_required",
                "You are not a member of this workspace.",
            ),
        });
    });
    await page.goto("/app/");
    await expect(page.getByRole("link", { name: /East array/ })).toBeVisible();
    session.changeLanguage("en");
    await focusWindow(page);
    const denial = page
        .getByRole("alert")
        .filter({ hasText: "You are not a member of this workspace." });
    await expect(denial).toBeVisible();
    const cardShown = await watchPlantCards(page);
    expect(await cardShown()).toBe(false);
    session.changeLanguage("tr");
    await focusWindow(page);
    await expect(page.locator("html")).toHaveAttribute("lang", "tr");
    const retry = page
        .getByRole("region", { name: "Santraller" })
        .getByRole("button", { name: "Tekrar dene", exact: true });
    await expect(retry).toBeVisible();
    await expect(denial).toBeVisible();
    expect(await cardShown()).toBe(false);
    await reached.promise;
    release.resolve();
    await expect(
        page
            .getByRole("alert")
            .filter({ hasText: "Bu çalışma alanının üyesi değilsiniz." }),
    ).toBeVisible();
    await expect(denial).toHaveCount(0);
    await expect(retry).toBeVisible();
    expect(await cardShown()).toBe(false);
});

test("a language change while reads fail keeps the earlier outages with the time of their answer and an open outage form", async ({
    page,
}) => {
    await page.clock.setFixedTime(now);
    const session = await signIn(page);
    await serveOutages(page, [activeOutage]);
    await openPlant(page, "Outages");
    await expect(outage(page)).toBeVisible();
    await page
        .getByRole("button", { name: "Report outage", exact: true })
        .click();
    await effectChoice(page, "plant_stopped").check();
    await writeTitle(page, "Grid fault");
    await page.route("**/plants/21/outages/", (route) =>
        route.request().method() === "GET"
            ? route.abort("internetdisconnected")
            : route.fallback(),
    );
    await page.clock.setFixedTime(new Date(now.getTime() + 7 * 60_000));
    session.changeLanguage("tr");
    await focusWindow(page);
    await expect(
        page.getByRole("heading", { name: "Kesintiler", exact: true }),
    ).toBeVisible();
    await expect(page.locator('input[name="title"]')).toHaveValue("Grid fault");
    await page.getByRole("button", { name: "Vazgeç", exact: true }).click();
    await expect(
        page
            .getByRole("alert")
            .filter({ hasText: "Yenilenemedi. Son yükleme: 15:00." }),
    ).toContainText("Pyracast'e ulaşılamadı.");
    await expect(outage(page)).toBeVisible();
});

test("a first outage list read that failed offers Retry, which reads it again", async ({
    page,
}) => {
    await page.clock.setFixedTime(now);
    await signIn(page);
    await serveOutages(page, [activeOutage]);
    await failFirstRead(page, "**/plants/21/outages/");
    await openPlant(page, "Outages");
    await retryFailedRead(page);
    await expect(outage(page)).toBeVisible();
});

test("a plant list that cannot be read offers Retry, which opens the plant", async ({
    page,
}) => {
    await page.clock.setFixedTime(now);
    await signIn(page);
    const plants = "**/api/tenants/1/sites/";
    await page.route(plants, answerBusy);
    await page.goto("/app/w/1/plants/11/forecast/");
    await retryFailedRead(page, () => page.unroute(plants, answerBusy));
    await expect(
        page.getByRole("heading", { name: "East array", level: 1 }),
    ).toBeVisible();
});

test("a plant list read that failed before the workspace list arrived is repeated by the screen", async ({
    page,
}) => {
    await page.clock.setFixedTime(now);
    await signIn(page);
    await failFirstRead(page, "**/api/tenants/1/sites/");
    const failed = page.waitForResponse("**/api/tenants/1/sites/");
    await page.route("**/api/tenants/", async (route) => {
        await failed;
        await route.fallback();
    });
    await page.goto("/app/w/1/plants/11/forecast/");
    await expect(
        page.getByRole("heading", { name: "East array", level: 1 }),
    ).toBeVisible();
});

test("a first inbox read that failed offers Retry, which reads it again", async ({
    page,
}) => {
    await page.clock.setFixedTime(now);
    await signIn(page);
    await failFirstRead(page, "**/change-requests/?*");
    await page.goto("/app/");
    await page
        .getByRole("button", { name: "Change requests", exact: true })
        .click();
    await retryFailedRead(page);
    await expect(page.getByText("No change requests.")).toBeVisible();
});

test("a first production read that failed offers Retry, which reads the day again", async ({
    page,
}) => {
    await page.clock.setFixedTime(now);
    await signIn(page);
    await serveProduction(page, [{ can_edit: true }]);
    await failFirstRead(page, "**/api/**/production/?*");
    await openPlant(page, "Production");
    await retryFailedRead(page);
    await expect(
        page.getByRole("button", { name: /^Edit 08:00/ }),
    ).toBeVisible();
});

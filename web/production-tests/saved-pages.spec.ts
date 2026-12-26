import {
    adminUser,
    defaultDisplayUnits,
    paged,
    plant,
    region,
    tenantRow,
} from "../tests/support/workspace";
import { accessibilityViolations } from "../tests/support/accessibility";
import { workerClock } from "../tests/support/saved-copy";
import { sessionAnswer } from "../tests/support/session";
import { expect, test, type Page } from "../tests/support/test";
import { workerState } from "../tests/support/worker-state";

const NOTICE_POLICY =
    "default-src 'none'; style-src 'unsafe-inline'; form-action 'none'; base-uri 'none'; frame-ancestors 'none'";
const TOKEN = "0123456789abcdef0123456789abcdef";
const KEY = { tenant: 3, site: 5, plant: 8 };
const FORECAST = "/app/w/3/plants/5/forecast/";
const PRODUCTION = "/app/w/3/plants/5/production/";
const HOUR = 3_600_000;
const DAY = 24 * HOUR;
const EXPIRED =
    "The saved figures were removed from this device because no one signed in here for 90 days or the device clock was changed.";

type Marked = Window & { violations?: string[] };
type Seed = {
    confirmedAge: number;
    dates: [string, ...string[]];
    name?: string;
    source?: string;
    installedOnly?: boolean;
};

const emitted = (time: number) =>
    new Date(time).toISOString().replace(".000Z", "Z");

function rows(date: string, extra: object) {
    const start = Date.parse(`${date}T09:00:00Z`);
    return [0, 1].map((index) => ({
        start: emitted(start + index * HOUR),
        end: emitted(start + (index + 1) * HOUR),
        mwh: 0.5 + index,
        ...extra,
    }));
}

const forecastDay = (date: string) => {
    const previous = emitted(Date.parse(`${date}T00:00:00Z`) - DAY).slice(
        0,
        10,
    );
    return {
        ...KEY,
        kind: "forecast",
        date,
        timezone: "Europe/Istanbul",
        freshness: "archived",
        stale_reason: null,
        unavailable_reason: null,
        issue: {
            version: "open-blend-v2",
            slot_at: `${previous}T02:45:00+03:00`,
            issued_at: `${previous}T03:00:00+03:00`,
        },
        total_mwh: 2,
        partial: false,
        affected: null,
        rows: rows(date, { affected_mwh: null }),
    };
};

const productionDay = (date: string, source: string) => ({
    ...KEY,
    kind: "production",
    date,
    timezone: "Europe/Istanbul",
    total_mwh: 2,
    complete: true,
    rows: rows(date, { quality: "valid", source, provisional: true }),
});

async function controlled(page: Page) {
    await page.goto("/app/");
    await page.evaluate(() => navigator.serviceWorker.ready);
    await page.reload();
    expect(
        await page.evaluate(() => navigator.serviceWorker.controller !== null),
    ).toBe(true);
}

async function seed(page: Page, seeded: Seed) {
    const now = await workerClock(page);
    const records = {
        holder: {
            user: 7,
            language: "en",
            session: "tag-1",
            active: true,
            confirmedAt: now - seeded.confirmedAge,
            removal: TOKEN,
            retryAt: null,
            installed: seeded.installedOnly,
        },
        plant: {
            ...KEY,
            name: seeded.name ?? "North field",
            workspace: "Solar Co",
            openedAt: null,
            attemptedAt: null,
            refreshedAt: now - 2 * HOUR,
            timezone: "Europe/Istanbul",
            readOn: "2026-11-12",
            displayUnits: defaultDisplayUnits,
        },
        days: [
            ...seeded.dates.map(forecastDay),
            productionDay(seeded.dates[0], seeded.source ?? "epias"),
        ],
    };
    await page.evaluate(async ({ holder, plant, days }) => {
        const request = indexedDB.open("pyracast-saved", 1);
        request.onupgradeneeded = () => {
            request.result.createObjectStore("holder");
            request.result.createObjectStore("plants", {
                keyPath: ["tenant", "site", "plant"],
            });
            request.result.createObjectStore("days", {
                keyPath: ["tenant", "site", "plant", "kind", "date"],
            });
        };
        const database = await new Promise<IDBDatabase>((resolve, reject) => {
            request.onsuccess = () => resolve(request.result);
            request.onerror = () =>
                reject(new Error("The copy could not be created."));
        });
        const transaction = database.transaction(
            ["holder", "plants", "days"],
            "readwrite",
        );
        transaction.objectStore("holder").put(holder, "holder");
        if (!holder.installed)
            transaction.objectStore("holder").put(true, ["on", holder.user]);
        transaction.objectStore("plants").put(plant);
        for (const day of days) transaction.objectStore("days").put(day);
        await new Promise((resolve, reject) => {
            transaction.oncomplete = resolve;
            transaction.onerror = () =>
                reject(new Error("The copy could not be written."));
        });
        database.close();
    }, records);
}

const stored = (page: Page) =>
    page.evaluate(async () => {
        const request = indexedDB.open("pyracast-saved");
        const database = await new Promise<IDBDatabase>((resolve, reject) => {
            request.onsuccess = () => resolve(request.result);
            request.onerror = () =>
                reject(new Error("The copy could not be opened."));
        });
        const transaction = database.transaction(
            ["holder", "plants", "days"],
            "readonly",
        );
        const read = (
            store: string,
            run: (store: IDBObjectStore) => IDBRequest,
        ) =>
            new Promise((resolve) => {
                run(transaction.objectStore(store)).onsuccess = (event) =>
                    resolve((event.target as IDBRequest).result);
            });
        const answer = {
            holder: (await read("holder", (store) => store.get("holder"))) as
                { active: boolean } | undefined,
            plants: await read("plants", (store) => store.count()),
            days: await read("days", (store) => store.count()),
        };
        database.close();
        return {
            active: answer.holder?.active ?? null,
            plants: answer.plants,
            days: answer.days,
        };
    });

async function offlineWithCopy(page: Page, seeded: Seed) {
    await controlled(page);
    await seed(page, seeded);
    await page.addInitScript(() => {
        const marked = window as Marked;
        marked.violations = [];
        document.addEventListener("securitypolicyviolation", (event) =>
            marked.violations?.push(event.effectiveDirective),
        );
    });
    await page.context().setOffline(true);
}

async function expectSavedPage(page: Page) {
    expect(await page.evaluate(() => document.scripts.length)).toBe(0);
    expect(await page.evaluate(() => (window as Marked).violations)).toEqual(
        [],
    );
    expect(await accessibilityViolations(page)).toEqual([]);
}

const pageWidth = (page: Page) =>
    page.evaluate(() => ({
        scroll: document.documentElement.scrollWidth,
        view: document.documentElement.clientWidth,
    }));

const fresh: Seed = { confirmedAge: DAY, dates: ["2026-11-11", "2026-11-12"] };

if (workerState === "figures")
    test.describe("saved pages of the worker", () => {
        test("an installed-only copy checks the display before showing a scriptless saved page", async ({
            page,
        }) => {
            await page.addInitScript(() => {
                Object.defineProperty(navigator, "standalone", { value: true });
            });
            await offlineWithCopy(page, { ...fresh, installedOnly: true });
            const saved = page.waitForResponse(
                (response) =>
                    response.request().headers()["x-pyracast-saved-display"] ===
                    "installed",
            );
            await page.goto(`${FORECAST}?date=2026-11-11`);
            expect((await saved).headers()["content-security-policy"]).toBe(
                NOTICE_POLICY,
            );
            await expect(
                page.getByRole("heading", { name: "North field", level: 1 }),
            ).toBeVisible();
            await expectSavedPage(page);
        });

        test("a held plant's address shows its saved figures and its links lead to the other held days", async ({
            page,
        }) => {
            await offlineWithCopy(page, fresh);
            const answer = await page.goto(`${FORECAST}?date=2026-11-11`);
            expect(answer?.status()).toBe(503);
            expect(answer?.fromServiceWorker()).toBe(true);
            expect(answer?.headers()["content-security-policy"]).toBe(
                NOTICE_POLICY,
            );
            expect(answer?.headers()["cache-control"]).toBe("no-store");
            await expect(
                page.getByRole("heading", {
                    name: "North field",
                    level: 1,
                }),
            ).toBeVisible();
            await expect(
                page.getByRole("heading", { name: "November 11, 2026" }),
            ).toBeVisible();
            await expect(
                page.getByText(/^Read from the server on .*, 2 hours ago\.$/),
            ).toBeVisible();
            await expect(
                page.getByRole("img", {
                    name: /^Energy per interval of North field/,
                }),
            ).toBeVisible();
            await expect(page.locator("[aria-current=page]")).toHaveText(
                "Forecast",
            );
            await expect(page.getByRole("row")).toHaveCount(3);
            const intervals = page.getByText("Interval values", {
                exact: true,
            });
            await intervals.click();
            await expect(page.getByRole("row")).toHaveCount(0);
            await intervals.click();
            await expect(page.getByRole("row")).toHaveCount(3);
            await expectSavedPage(page);

            await page.getByRole("link", { name: "Next saved day" }).click();
            await expect(page).toHaveURL(`${FORECAST}?date=2026-11-12`);
            await expect(
                page.getByRole("heading", { name: "November 12, 2026" }),
            ).toBeVisible();

            await page.getByRole("link", { name: "Production" }).click();
            await expect(page).toHaveURL(PRODUCTION);
            await expect(
                page.getByRole("heading", {
                    name: "North field",
                    level: 1,
                }),
            ).toBeVisible();
            await expect(page.locator("[aria-current=page]")).toHaveText(
                "Production",
            );
            await expect(page.getByText("Complete day")).toBeVisible();
            await expect(
                page.getByRole("img", {
                    name: /^Energy per interval of North field/,
                }),
            ).toBeVisible();
            await expect(
                page.getByRole("cell", { name: "Provisional" }),
            ).toHaveCount(2);
            await expectSavedPage(page);
        });

        test("the application's address lists the saved plants", async ({
            page,
        }) => {
            await offlineWithCopy(page, fresh);
            const answer = await page.goto("/app/");
            expect(answer?.status()).toBe(503);
            await expect(
                page.getByRole("heading", {
                    name: "Saved plants",
                    level: 1,
                }),
            ).toBeVisible();
            await expect(
                page.getByText(/If you came here from an invitation link/),
            ).toHaveCount(0);
            await page.getByRole("link", { name: "North field" }).click();
            await expect(page).toHaveURL(FORECAST);
            await expect(
                page.getByRole("heading", {
                    name: "North field",
                    level: 1,
                }),
            ).toBeVisible();
        });

        test("stored text wraps at phone width and a wide table scrolls inside itself", async ({
            page,
        }) => {
            const name = "N".repeat(200);
            await page.setViewportSize({ width: 360, height: 740 });
            await offlineWithCopy(page, {
                ...fresh,
                name,
                source: "S".repeat(120),
            });
            for (const [address, saved] of [
                ["/app/", page.getByRole("link", { name })],
                [
                    `${FORECAST}?date=2026-11-11`,
                    page.getByRole("heading", {
                        name,
                        level: 1,
                    }),
                ],
                [
                    PRODUCTION,
                    page.getByRole("heading", {
                        name,
                        level: 1,
                    }),
                ],
            ] as const) {
                await page.goto(address);
                await expect(saved, address).toBeVisible();
                const width = await pageWidth(page);
                expect(width.scroll, address).toBeLessThanOrEqual(width.view);
            }
            const table = page.getByRole("region", {
                name: "Energy per interval",
            });
            await expect(table).toBeVisible();
            const scrolls = await table.evaluate(
                (region) => region.scrollWidth > region.clientWidth,
            );
            expect(scrolls).toBe(true);
            await expectSavedPage(page);
        });

        test("a copy outside its 90 days is emptied, keeps its holder and the notice says so once", async ({
            page,
        }) => {
            await offlineWithCopy(page, { ...fresh, confirmedAge: 91 * DAY });
            await page.goto(`${FORECAST}?date=2026-11-11`);
            await expect(page.getByText(EXPIRED)).toBeVisible();
            await expect(page.getByText("North field")).toHaveCount(0);
            expect(await stored(page)).toEqual({
                active: true,
                plants: 0,
                days: 0,
            });
            await page.reload();
            await expect(
                page.getByRole("heading", {
                    name: "Pyracast cannot be reached",
                }),
            ).toBeVisible();
            await expect(page.getByText(EXPIRED)).toHaveCount(0);
        });

        test("two pages that open an expired copy together say once that it was emptied", async ({
            page,
            context,
        }) => {
            await offlineWithCopy(page, { ...fresh, confirmedAge: 91 * DAY });
            const other = await context.newPage();
            await Promise.all(
                [page, other].map((opened) =>
                    opened.goto(`${FORECAST}?date=2026-11-11`),
                ),
            );
            const told = await Promise.all(
                [page, other].map((opened) =>
                    opened.getByText(EXPIRED).count(),
                ),
            );
            expect([...told].sort()).toEqual([0, 1]);
            for (const opened of [page, other])
                await expect(opened.getByText("North field")).toHaveCount(0);
            expect(await stored(page)).toEqual({
                active: true,
                plants: 0,
                days: 0,
            });
        });

        test("removing the saved figures leaves no saved page", async ({
            page,
        }) => {
            await offlineWithCopy(page, fresh);
            await page.goto(`${FORECAST}?date=2026-11-11`);
            await page
                .getByRole("link", {
                    name: "Remove saved figures from this device",
                })
                .click();
            await expect(
                page.getByRole("heading", {
                    name: "Remove saved figures from this device?",
                }),
            ).toBeVisible();
            expect((await stored(page)).plants).toBe(1);
            await page
                .getByRole("link", {
                    name: "Remove saved figures",
                    exact: true,
                })
                .click();
            await expect(
                page.getByText(
                    "The saved figures were removed from this device.",
                ),
            ).toBeVisible();
            expect(await stored(page)).toEqual({
                active: false,
                plants: 0,
                days: 0,
            });
            await page.goto(`${FORECAST}?date=2026-11-11`);
            await expect(
                page.getByRole("heading", {
                    name: "Pyracast cannot be reached",
                }),
            ).toBeVisible();
            await expect(page.getByText("North field")).toHaveCount(0);
            await expect(page.getByRole("table")).toHaveCount(0);
        });
    });

if (workerState === "figures")
    test("a support visit does not add a saved page and Back hides the departed workspace", async ({
        page,
    }) => {
        const workspace = "/app/w/7/";
        const consolePath = "/admin/workspaces/7/";
        const visitedName = "Visited customer";
        const visitedPlant = "Visited site";
        await controlled(page);
        await page.clock.setSystemTime(await workerClock(page));
        await seed(page, fresh);
        const now = await page.evaluate(() => Date.now());
        const returning = Promise.withResolvers<void>();
        const release = Promise.withResolvers<void>();
        let goingBack = false;
        let current: {
            visit_id: number;
            tenant_id: number;
            workspace: string;
            ends_at: string;
        } | null = {
            visit_id: 47,
            tenant_id: 7,
            workspace: visitedName,
            ends_at: new Date(now + 30 * 60_000).toISOString(),
        };
        await page.route("**/api/session/", async (route) => {
            if (goingBack) {
                returning.resolve();
                await release.promise;
            }
            await route.fulfill({
                json: {
                    ...sessionAnswer(
                        {
                            user: { ...adminUser, id: 7 },
                            tag: "tag-1",
                        },
                        null,
                    ),
                    support: current,
                },
            });
        });
        await page.route("**/api/tenants/", (route) =>
            route.fulfill({
                json: paged(
                    route.request().headers()["x-support-visit"] === "47"
                        ? [
                              tenantRow({
                                  id: 7,
                                  name: visitedName,
                                  role: "admin",
                              }),
                          ]
                        : [],
                ),
            }),
        );
        await page.route("**/api/tenants/7/sites/", (route) =>
            route.fulfill({
                json: paged([
                    {
                        ...region,
                        name: visitedPlant,
                        plant: { ...plant, name: visitedPlant },
                        reminder: null,
                    },
                ]),
            }),
        );
        await page.route("**/api/session/support/end/", async (route) => {
            current = null;
            await route.fulfill({ status: 204 });
        });
        await page.route("**/admin/workspaces/7/", (route) =>
            route.fulfill({
                contentType: "text/html",
                body: "<h1>Console</h1>",
            }),
        );

        await page.goto(workspace);
        await expect(
            page.getByRole("region", { name: "Support visit" }),
        ).toBeVisible();
        await expect(
            page.getByText(visitedPlant, { exact: true }).first(),
        ).toBeVisible();
        const offline = await page.context().newPage();
        await page.context().setOffline(true);
        const response = await offline.goto(
            `${workspace}plants/${region.id}/forecast/`,
        );
        expect(response?.fromServiceWorker()).toBe(true);
        await expect(
            offline.getByText(visitedPlant, { exact: true }),
        ).toHaveCount(0);
        await expect(
            offline.getByText(visitedName, { exact: true }),
        ).toHaveCount(0);
        await page.context().setOffline(false);
        await offline.close();

        await page.getByRole("button", { name: "Leave" }).click();
        await expect(page).toHaveURL(consolePath);
        goingBack = true;
        await page.goBack({ waitUntil: "commit" });
        try {
            await returning.promise;
            await expect(
                page.getByText(visitedPlant, { exact: true }),
            ).toHaveCount(0);
            await expect(
                page.getByText(visitedName, { exact: true }),
            ).toHaveCount(0);
        } finally {
            release.resolve();
        }
        expect(await stored(page)).toEqual({
            active: null,
            plants: 0,
            days: 0,
        });
    });

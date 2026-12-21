import type { BrowserContext } from "@playwright/test";
import { expect, instant, test, type Page } from "./support/test";
import { errorBody } from "./support/errors";
import {
    accountWith,
    firstAccount,
    invitationPreview,
    mockApi,
    paged,
    region,
    tenantRow,
    plant,
    type AccountState,
} from "./support/workspace";
import {
    focusWindow,
    isMarked,
    markDocument,
    secondAccount,
    serveSession,
    sessionAnswer,
} from "./support/session";
import {
    anEndedMark,
    controlVisibility,
    countReads,
    countWrites,
    daysAnswer,
    heldPlantOf,
    holderOf,
    holdWrite,
    loadStore,
    offMark,
    onBlankPage,
    plantKey,
    readCopy,
    readHeld,
    refuseWrites,
    seedCopy,
    supplyRegistration,
    workerShows,
    writeStore,
} from "./support/saved-copy";
import { savedFiguresOff } from "./support/worker-state";

test.skip(
    savedFiguresOff,
    "The setting and the refresh exist only while saved figures are on.",
);

const minute = 60_000;
const setting = {
    en: {
        label: "Open figures without a connection",
        hint: "Your figures are kept on this device, where anyone using this browser can read them without signing in until you sign out or turn this off.",
        heading: "Account",
    },
    tr: {
        label: "Değerleri bağlantı olmadan aç",
        hint: "Değerleriniz bu cihazda saklanır; bu tarayıcıyı kullanan herkes, siz çıkış yapana veya bunu kapatana kadar onları giriş yapmadan okuyabilir.",
        heading: "Hesap",
    },
} as const;
const removedTexts = {
    en: [
        "Keep figures on this device",
        "Turn on",
        "Not now",
        "Remove from this device",
    ],
    tr: [
        "Değerleri bu cihazda sakla",
        "Aç",
        "Şimdi değil",
        "Bu cihazdan kaldır",
    ],
} as const;
const daysPath = /\/api\/tenants\/\d+\/regions\/\d+\/plants\/\d+\/days\/$/;
const owner = { user: 1, session: "tag-a" };
const storeLock = "pyracast.saved-copy";
const refreshLock = "pyracast-saved-refresh";

async function signedIn(page: Page, account?: AccountState) {
    const state = await mockApi(page, account && { account });
    await serveSession(page, state);
    return state;
}

async function pauseClock(page: Page) {
    const now = await page.evaluate(() => Date.now());
    await page.clock.pauseAt(now + 1_000);
}

function lockClient(page: Page) {
    return page.evaluate(() =>
        navigator.locks.request(`probe-${Math.random()}`, async (lock) => {
            const { held = [] } = await navigator.locks.query();
            return (
                held.find((entry) => entry.name === lock?.name)?.clientId ?? ""
            );
        }),
    );
}

function waitingFor(page: Page, client: string) {
    return page.evaluate(
        async ({ client, name }) => {
            const { pending = [] } = await navigator.locks.query();
            return pending.filter(
                (entry) => entry.name === name && entry.clientId === client,
            ).length;
        },
        { client, name: storeLock },
    );
}

// A blank page takes the copy's lock at each `take`, queued behind every request already waiting, and gives back the oldest hold at each `release`.
async function lockTaker(context: BrowserContext) {
    const holder = await context.newPage();
    await onBlankPage(holder);
    const client = await lockClient(holder);
    return {
        waiting: () => waitingFor(holder, client),
        waitingFor: (other: string) => waitingFor(holder, other),
        granted: () =>
            holder.evaluate(
                () =>
                    (Reflect.get(window, "granted") as number | undefined) ?? 0,
            ),
        take: () =>
            holder.evaluate((name) => {
                const holds = (Reflect.get(window, "holds") ??
                    []) as (() => void)[];
                Object.assign(window, { holds });
                void navigator.locks.request(
                    name,
                    () =>
                        new Promise<void>((resolve) => {
                            const granted = Reflect.get(window, "granted") as
                                number | undefined;
                            Object.assign(window, {
                                granted: (granted ?? 0) + 1,
                            });
                            holds.push(resolve);
                        }),
                );
            }, storeLock),
        release: () =>
            holder.evaluate(() =>
                (Reflect.get(window, "holds") as (() => void)[]).shift()?.(),
            ),
    };
}

function lockFree(page: Page, name: string) {
    return page.evaluate(async (name) => {
        const { held = [], pending = [] } = await navigator.locks.query();
        return ![...held, ...pending].some((entry) => entry.name === name);
    }, name);
}

function refreshIdle(page: Page) {
    return lockFree(page, refreshLock);
}

function storeLockFree(page: Page) {
    return lockFree(page, storeLock);
}

function plants(page: Page) {
    return page.getByRole("heading", { name: "Plants", exact: true });
}

function plantHeading(page: Page) {
    return page.getByRole("heading", { name: "East array", level: 1 });
}

type DaysRequest = { path: string; at: number };

async function serveDays(
    page: Page,
    answer: (path: string) => number | object = () => daysAnswer(),
) {
    const requests: DaysRequest[] = [];
    await page.route(daysPath, async (route) => {
        const path = new URL(route.request().url()).pathname;
        requests.push({
            path,
            at: await page.evaluate(() => Date.now()),
        });
        const result = answer(path);
        if (typeof result === "number")
            await route.fulfill({
                status: result,
                json: errorBody(
                    result === 429 ? "throttled" : "busy",
                    "Refused.",
                    result === 429 ? { retry_after: 600 } : {},
                ),
            });
        else await route.fulfill({ json: result });
    });
    return requests;
}

function countRequests(page: Page, pathname: string) {
    let count = 0;
    page.on("request", (request) => {
        if (new URL(request.url()).pathname === pathname) count += 1;
    });
    return () => count;
}

function keepSetting(page: Page, language: keyof typeof setting = "en") {
    return page.getByRole("checkbox", { name: setting[language].label });
}

function settingsHeading(page: Page, language: keyof typeof setting = "en") {
    return page.getByRole("heading", {
        name: setting[language].heading,
        exact: true,
        level: 1,
    });
}

async function expectNoRemovedTexts(
    page: Page,
    language: keyof typeof setting = "en",
) {
    for (const text of removedTexts[language])
        await expect(page.getByText(text, { exact: true })).toHaveCount(0);
}

// The person turned keeping off on this device before.
async function turnedOffBefore(page: Page) {
    await seedCopy(page, {
        holder: null,
        plants: [],
        days: [],
        marks: [offMark()],
    });
}

async function expectTurnedOff(page: Page) {
    await expect
        .poll(() => readCopy(page))
        .toMatchObject({ plants: 0, days: 0, marks: [offMark()] });
    expect((await readCopy(page)).holder).toBeUndefined();
    expect(await workerShows(page)).toBe(false);
}

async function expectKept(page: Page, session = "tag-a") {
    await expect.poll(async () => (await readCopy(page)).days).toBe(2);
    expect((await readCopy(page)).holder).toMatchObject({
        session,
        active: true,
    });
    expect(await workerShows(page)).toBe(true);
}

const savingFailed = "Could not be saved.";

function settingPanel(page: Page) {
    return page.locator("section", { has: keepSetting(page) });
}

async function expectSaving(page: Page, saving: boolean) {
    if (saving) {
        await expect(settingPanel(page)).toHaveAttribute("aria-busy", "true");
        await expect(
            page.getByRole("status").filter({ hasText: "Saving…" }),
        ).toBeVisible();
    } else {
        await expect(settingPanel(page)).not.toHaveAttribute("aria-busy");
        await expect(page.getByText("Saving…", { exact: true })).toHaveCount(0);
    }
}

// Records, for every page of the origin, the session of each holder a transaction is asked to write, committed or not.
async function recordHolderWrites(page: Page) {
    await page.addInitScript(() => {
        const put = Object.getOwnPropertyDescriptor(
            IDBObjectStore.prototype,
            "put",
        )!.value as (
            this: IDBObjectStore,
            ...operands: unknown[]
        ) => IDBRequest;
        Object.defineProperty(IDBObjectStore.prototype, "put", {
            configurable: true,
            writable: true,
            value: function (this: IDBObjectStore, ...operands: unknown[]) {
                if (operands[1] === "holder") {
                    const written = JSON.parse(
                        window.localStorage.getItem("holderWrites") ?? "[]",
                    ) as unknown[];
                    written.push(
                        (operands[0] as { session?: unknown }).session,
                    );
                    window.localStorage.setItem(
                        "holderWrites",
                        JSON.stringify(written),
                    );
                }
                return put.apply(this, operands);
            },
        });
    });
}

function holderWrites(page: Page) {
    return page.evaluate(
        () =>
            JSON.parse(
                window.localStorage.getItem("holderWrites") ?? "[]",
            ) as unknown[],
    );
}

async function openSettings(page: Page) {
    await page.goto("/app/account/");
    await expect(settingsHeading(page)).toBeVisible();
    await expect(keepSetting(page)).toBeVisible();
}

function heldTotals(page: Page) {
    return readHeld(page).then(({ days }) =>
        days.map((day) => [day.kind, day.date, day.total_mwh]),
    );
}

async function heldCopy(page: Page, plants: unknown[]) {
    await seedCopy(page, {
        holder: holderOf({ confirmedAt: instant.getTime() }),
        plants,
        days: [],
    });
}

async function databaseNames(page: Page) {
    return page.evaluate(async () =>
        (await indexedDB.databases()).map(({ name }) => name),
    );
}

test("without the worker's registration neither the workspace nor the settings keep figures, and no database is created", async ({
    page,
}) => {
    const registration = await supplyRegistration(page, { late: true });
    await signedIn(page);
    const reads = await serveDays(page);
    await page.goto("/app/w/1/");
    await expect(plants(page)).toBeVisible();
    await page.goto("/app/account/");
    await expect(settingsHeading(page)).toBeVisible();
    await expect.poll(registration.lookups).toBeGreaterThanOrEqual(2);
    await expect(page.getByText(setting.en.label)).toHaveCount(0);
    expect(await databaseNames(page)).not.toContain("pyracast-saved");
    expect(reads).toEqual([]);
});

test("a person who opens a workspace has its plant and figures kept without any action, and the setting turns keeping off and on again", async ({
    page,
}) => {
    await supplyRegistration(page);
    const account = await signedIn(page);
    const requests = await serveDays(page);
    await page.goto("/app/w/1/");
    await expect(plants(page)).toBeVisible();
    await expect
        .poll(() => heldTotals(page))
        .toEqual([
            ["forecast", "2026-11-11", 1.5],
            ["production", "2026-11-09", 1.2],
        ]);
    expect(requests.map(({ path }) => path)).toEqual([
        "/api/tenants/1/regions/11/plants/21/days/",
    ]);
    expect(await readCopy(page)).toMatchObject({
        version: 1,
        holder: { user: 1, session: "tag-a", active: true, retryAt: null },
        plants: 1,
        days: 2,
        marks: [],
    });
    expect(await workerShows(page)).toBe(true);
    expect((await readHeld(page)).plants).toEqual([
        expect.objectContaining({
            ...plantKey,
            name: "East array",
            workspace: "Sunfield Energy",
            openedAt: null,
            readOn: "2026-11-10",
            timezone: "Europe/Istanbul",
        }),
    ]);
    await expectNoRemovedTexts(page);
    await expect(page.getByText(setting.en.label)).toHaveCount(0);

    await page.getByRole("button", { name: "Account", exact: true }).click();
    await expect(settingsHeading(page)).toBeVisible();
    await expect(keepSetting(page)).toBeChecked();
    await expect(keepSetting(page)).toHaveAccessibleDescription(
        setting.en.hint,
    );
    await keepSetting(page).click();
    await expect(keepSetting(page)).not.toBeChecked();
    await expectTurnedOff(page);
    await page.reload();
    await expect(keepSetting(page)).not.toBeChecked();
    account.current = { ...firstAccount, tag: "tag-b" };
    await page.goto("/app/w/1/");
    await expect(plants(page)).toBeVisible();
    await openSettings(page);
    await expect(keepSetting(page)).not.toBeChecked();
    await expectTurnedOff(page);
    expect(requests).toHaveLength(1);

    await keepSetting(page).click();
    await expect(keepSetting(page)).toBeChecked();
    await expectKept(page, "tag-b");
    expect((await readCopy(page)).marks).toEqual([]);
    await page.getByRole("button", { name: "Sign out", exact: true }).click();
    await expect(
        page.getByRole("heading", { name: "Welcome back" }),
    ).toBeVisible();
    expect(await readCopy(page)).toMatchObject({
        plants: 0,
        days: 0,
        marks: [anEndedMark("tag-b")],
    });
    expect(await workerShows(page)).toBe(false);
});

for (const language of ["en", "tr"] as const)
    test(`on a 360 pixel wide screen in ${language} the setting fits, describes itself and turns off and on from the keyboard`, async ({
        page,
    }) => {
        await page.setViewportSize({ width: 360, height: 740 });
        await supplyRegistration(page);
        const account = await mockApi(page, {
            account: {
                current: accountWith({ language_preference: language }),
            },
        });
        await page.route("**/api/session/", (route) =>
            route.fulfill({
                json: { ...sessionAnswer(account.current, null), language },
            }),
        );
        await serveDays(page);
        await page.goto("/app/account/");
        await expect(settingsHeading(page, language)).toBeVisible();
        const box = keepSetting(page, language);
        await expect(box).toBeChecked();
        await expect(page.getByText(setting[language].hint)).toBeVisible();
        await expect(box).toHaveAccessibleDescription(setting[language].hint);
        await expectNoRemovedTexts(page, language);
        const target = await page
            .locator("label.check-field", { has: box })
            .boundingBox();
        expect(target?.width).toBeGreaterThanOrEqual(44);
        expect(target?.height).toBeGreaterThanOrEqual(44);
        expect(
            await page.evaluate(() => document.documentElement.scrollWidth),
        ).toBeLessThanOrEqual(360);
        await expect.poll(async () => (await readCopy(page)).days).toBe(2);
        await box.focus();
        await page.keyboard.press("Tab");
        await page.keyboard.press("Shift+Tab");
        await expect(box).toBeFocused();
        await page.keyboard.press("Space");
        await expect(box).not.toBeChecked();
        await expectTurnedOff(page);
        await expect(box).toBeFocused();
        await page.keyboard.press("Space");
        await expect(box).toBeChecked();
        await expect.poll(async () => (await readCopy(page)).days).toBe(2);
    });

test("a device that refuses to create the copy shows the setting off with the failure, keeps no database and reads no days", async ({
    page,
}) => {
    await page.addInitScript(() => {
        IDBDatabase.prototype.createObjectStore = () => {
            throw new DOMException("Refused.", "QuotaExceededError");
        };
    });
    await supplyRegistration(page);
    await signedIn(page);
    const requests = await serveDays(page);
    await page.goto("/app/account/");
    await expect(settingsHeading(page)).toBeVisible();
    await expect(page.getByText(savingFailed, { exact: true })).toBeVisible();
    await expect(keepSetting(page)).not.toBeChecked();
    expect(await databaseNames(page)).not.toContain("pyracast-saved");
    expect(requests).toEqual([]);
});

test("a turn-on in the settings that waited while another window changed the session changes nothing, and the new session keeps its own figures", async ({
    page,
    context,
}) => {
    const account: AccountState = { current: firstAccount };
    await turnedOffBefore(page);
    const other = await context.newPage();
    for (const tab of [page, other]) {
        await recordHolderWrites(tab);
        await supplyRegistration(tab);
        await signedIn(tab, account);
        await serveDays(tab);
        await openSettings(tab);
        await expect(keepSetting(tab)).not.toBeChecked();
    }
    await markDocument(other);
    const [mine, theirs] = [await lockClient(page), await lockClient(other)];
    const lock = await lockTaker(context);
    await lock.take();
    await expect.poll(lock.granted).toBe(1);
    await pauseClock(page);
    account.current = { ...firstAccount, tag: "tag-b" };
    await focusWindow(other);
    await expect.poll(() => lock.waitingFor(theirs)).toBe(1);
    await lock.take();
    await expect.poll(lock.waiting).toBe(1);
    await keepSetting(page).click();
    await expect(keepSetting(page)).toBeChecked();
    await expect.poll(() => lock.waitingFor(mine)).toBe(1);
    await lock.release();
    await expect.poll(lock.granted).toBe(2);
    await expect
        .poll(() =>
            page.evaluate(() =>
                window.localStorage.getItem("pyracast.sessionTag"),
            ),
        )
        .toBe("tag-b");
    await lock.release();
    await page.clock.resume();
    await expect.poll(() => isMarked(other).catch(() => "loading")).toBe(false);
    await expect(keepSetting(other)).toBeChecked();
    await expect.poll(async () => (await readCopy(other)).days).toBe(2);
    expect((await readCopy(other)).holder).toMatchObject({
        session: "tag-b",
        active: true,
    });
    expect(await holderWrites(page)).toContain("tag-b");
    expect(await holderWrites(page)).not.toContain("tag-a");
});

test("a window opened while another window's sign-out is in flight keeps nothing for the departing session, and the worker shows nothing afterwards", async ({
    page,
    context,
}) => {
    const account: AccountState = { current: firstAccount };
    await signedIn(page, account);
    await page.goto("/app/account/");
    await expect(settingsHeading(page)).toBeVisible();
    let answer!: () => void;
    const answered = new Promise<void>((resolve) => (answer = resolve));
    const sent = page.waitForRequest(
        (request) => request.method() === "DELETE",
    );
    await page.route("**/api/auth/browser/v1/auth/session", async (route) => {
        if (route.request().method() !== "DELETE") return route.fallback();
        await answered;
        await route.fallback();
    });
    await page.getByRole("button", { name: "Sign out", exact: true }).click();
    await sent;
    expect(await readCopy(page)).toMatchObject({
        marks: [anEndedMark("tag-a")],
    });
    const other = await context.newPage();
    await supplyRegistration(other);
    await signedIn(other, account);
    const reads = await serveDays(other);
    const writes = await countWrites(other);
    await other.goto("/app/w/1/");
    await expect(plants(other)).toBeVisible();
    await expect.poll(writes).toBe(2);
    answer();
    await expect(
        page.getByRole("heading", { name: "Welcome back" }),
    ).toBeVisible();
    await expect(
        other.getByRole("heading", { name: "Welcome back" }),
    ).toBeVisible();
    expect(await readCopy(other)).toMatchObject({
        plants: 0,
        days: 0,
        marks: [anEndedMark("tag-a")],
    });
    expect((await readCopy(other)).holder).toBeUndefined();
    expect(reads).toEqual([]);
    expect(await workerShows(other)).toBe(false);
});

test("an off while another window holds the copy's lock past two seconds is written at once, and the worker shows nothing", async ({
    page,
    context,
}) => {
    await supplyRegistration(page);
    await signedIn(page);
    await serveDays(page);
    await page.goto("/app/w/1/");
    await expect(plants(page)).toBeVisible();
    await expectKept(page);
    await openSettings(page);
    const lock = await lockTaker(context);
    await lock.take();
    await expect.poll(lock.granted).toBe(1);
    await pauseClock(page);
    await keepSetting(page).click();
    await expect(keepSetting(page)).not.toBeChecked();
    await expectTurnedOff(page);
    await page.clock.runFor(2_000);
    await lock.release();
    await page.clock.resume();
    await page.reload();
    await expect(keepSetting(page)).not.toBeChecked();
    await expectTurnedOff(page);
});

test("an off in one window while another window's default keeping waits for the lock ends off, without figures, in both windows", async ({
    page,
    context,
}) => {
    const account: AccountState = { current: firstAccount };
    const other = await context.newPage();
    const reads: DaysRequest[][] = [];
    const registrations: Awaited<ReturnType<typeof supplyRegistration>>[] = [];
    for (const [tab, address] of [
        [page, "/app/account/"],
        [other, "/app/w/1/"],
    ] as const) {
        registrations.push(await supplyRegistration(tab, { late: true }));
        await signedIn(tab, account);
        reads.push(await serveDays(tab));
        await tab.goto(address);
    }
    await expect(settingsHeading(page)).toBeVisible();
    await expect(plants(other)).toBeVisible();
    const lock = await lockTaker(context);
    await lock.take();
    await expect.poll(lock.granted).toBe(1);
    for (const registration of registrations) await registration.complete();
    await expect(keepSetting(page)).toBeChecked();
    const [mine, theirs] = [await lockClient(page), await lockClient(other)];
    await expect.poll(() => lock.waitingFor(mine)).toBe(1);
    await expect.poll(() => lock.waitingFor(theirs)).toBe(1);
    await keepSetting(page).click();
    await expect(keepSetting(page)).not.toBeChecked();
    expect((await readCopy(page)).marks).toEqual([offMark()]);
    await lock.release();
    await expect.poll(() => storeLockFree(page)).toBe(true);
    await expectTurnedOff(page);
    await expect(keepSetting(page)).not.toBeChecked();
    await other.getByRole("button", { name: "Account", exact: true }).click();
    await expect(keepSetting(other)).not.toBeChecked();
    expect(reads.flat()).toEqual([]);
});

test("a choice the device cannot store keeps the field and the stored state and says it could not be saved", async ({
    page,
}) => {
    const choices = await refuseWrites(page, "off");
    await supplyRegistration(page);
    await signedIn(page);
    await serveDays(page);
    await openSettings(page);
    await expectKept(page);
    await choices.refuse();
    await keepSetting(page).click();
    await expect(page.getByText(savingFailed, { exact: true })).toBeVisible();
    await expect(keepSetting(page)).toBeChecked();
    await expectSaving(page, false);
    await expectKept(page);

    await choices.allow();
    await keepSetting(page).click();
    await expect(keepSetting(page)).not.toBeChecked();
    await expect(page.getByText(savingFailed, { exact: true })).toHaveCount(0);
    await expectTurnedOff(page);

    await choices.refuse();
    await keepSetting(page).click();
    await expect(page.getByText(savingFailed, { exact: true })).toBeVisible();
    await expect(keepSetting(page)).not.toBeChecked();
    await expectTurnedOff(page);
});

test("a choice that could not be stored gives way to the state another window stored since, without the message", async ({
    page,
    context,
}) => {
    const account: AccountState = { current: firstAccount };
    const choices = await refuseWrites(page, "off");
    const other = await context.newPage();
    for (const tab of [page, other]) {
        await supplyRegistration(tab);
        await signedIn(tab, account);
        await serveDays(tab);
        await openSettings(tab);
    }
    await expectKept(page);
    await choices.refuse();
    await keepSetting(page).click();
    await expect(page.getByText(savingFailed, { exact: true })).toBeVisible();
    await expect(keepSetting(page)).toBeChecked();
    await keepSetting(other).click();
    await expect(keepSetting(other)).not.toBeChecked();
    await expect(keepSetting(page)).not.toBeChecked();
    await expect(page.getByText(savingFailed, { exact: true })).toHaveCount(0);
    await expectTurnedOff(page);
});

test("while a choice is written the setting keeps its stored state and says it is saving, and it changes once the store committed", async ({
    page,
}) => {
    const write = await holdWrite(page);
    await supplyRegistration(page);
    await signedIn(page);
    await serveDays(page);
    await openSettings(page);
    await expectKept(page);
    await write.arm("off");
    await pauseClock(page);
    await keepSetting(page).click();
    await expect.poll(write.held).toBe(true);
    await expectSaving(page, true);
    await expect(keepSetting(page)).toBeChecked();
    await write.release();
    await expect(keepSetting(page)).not.toBeChecked();
    await expectSaving(page, false);
    await page.clock.resume();
    await expectTurnedOff(page);
});

test("a read of the device that fails keeps the setting of a known copy, which can still turn keeping off", async ({
    page,
}) => {
    const registration = await supplyRegistration(page);
    await signedIn(page);
    await serveDays(page);
    await openSettings(page);
    await expectKept(page);
    await expect(keepSetting(page)).toBeChecked();
    await registration.fail();
    const before = await registration.lookups();
    await page.evaluate(() =>
        document.dispatchEvent(new Event("visibilitychange")),
    );
    await expect.poll(registration.lookups).toBeGreaterThan(before);
    await expect(keepSetting(page)).toBeChecked();
    await keepSetting(page).click();
    await expect(keepSetting(page)).not.toBeChecked();
    await expectTurnedOff(page);
});

test("a turn-on in the settings still waiting for the lock when a sign-out begins keeps nothing, and the worker shows nothing", async ({
    page,
    context,
}) => {
    await turnedOffBefore(page);
    await supplyRegistration(page);
    await signedIn(page);
    const reads = await serveDays(page);
    await openSettings(page);
    await expect(keepSetting(page)).not.toBeChecked();
    const mine = await lockClient(page);
    const lock = await lockTaker(context);
    await lock.take();
    await expect.poll(lock.granted).toBe(1);
    await pauseClock(page);
    await keepSetting(page).click();
    await expect(keepSetting(page)).toBeChecked();
    await expect.poll(() => lock.waitingFor(mine)).toBe(1);
    let answer!: () => void;
    const answered = new Promise<void>((resolve) => (answer = resolve));
    const sent = page.waitForRequest(
        (request) => request.method() === "DELETE",
    );
    await page.route("**/api/auth/browser/v1/auth/session", async (route) => {
        if (route.request().method() !== "DELETE") return route.fallback();
        await answered;
        await route.fallback();
    });
    await page.getByRole("button", { name: "Sign out", exact: true }).click();
    await sent;
    expect((await readCopy(page)).marks).toEqual([anEndedMark("tag-a")]);
    await lock.release();
    await expect.poll(() => storeLockFree(page)).toBe(true);
    expect((await readCopy(page)).holder).toBeUndefined();
    expect(await workerShows(page)).toBe(false);
    await page.clock.resume();
    answer();
    await expect(
        page.getByRole("heading", { name: "Welcome back" }),
    ).toBeVisible();
    expect((await readCopy(page)).holder).toBeUndefined();
    expect(reads).toEqual([]);
});

test("a workspace screen whose worker registers after it showed starts keeping, and the setting appears", async ({
    page,
}) => {
    const registration = await supplyRegistration(page, { late: true });
    await signedIn(page);
    const reads = await serveDays(page);
    await page.goto("/app/w/1/");
    await expect(plants(page)).toBeVisible();
    await expect.poll(registration.lookups).toBeGreaterThan(0);
    expect((await readCopy(page)).holder).toBeUndefined();
    await registration.complete();
    await expectKept(page);
    expect(reads).toHaveLength(1);
    await page.getByRole("button", { name: "Account", exact: true }).click();
    await expect(keepSetting(page)).toBeChecked();
});

test("a turn-on in the settings that commits after another window read the figures starts that window's refresh once it commits", async ({
    page,
    context,
}) => {
    const write = await holdWrite(page);
    await turnedOffBefore(page);
    const visibility = await controlVisibility(page);
    const other = await context.newPage();
    const otherReads = await countReads(other);
    const otherCreation = await refuseWrites(other, "holder");
    const reads: DaysRequest[][] = [];
    for (const [tab, address] of [
        [page, "/app/account/"],
        [other, "/app/w/1/"],
    ] as const) {
        await supplyRegistration(tab);
        await signedIn(tab);
        reads.push(await serveDays(tab));
        await tab.goto(address);
    }
    await expect(plants(other)).toBeVisible();
    await expect(keepSetting(page)).not.toBeChecked();
    await otherCreation.refuse();
    await visibility.hide();
    await write.arm();
    await pauseClock(page);
    await keepSetting(page).click();
    await expect.poll(write.held).toBe(true);
    const readBefore = await otherReads();
    await other.evaluate(() =>
        document.dispatchEvent(new Event("visibilitychange")),
    );
    await expect.poll(otherReads).toBeGreaterThan(readBefore);
    await page.clock.runFor(2_000);
    expect(reads.flat()).toEqual([]);
    await write.release();
    await page.clock.resume();
    await expect.poll(() => reads[1]?.length).toBe(1);
    expect(reads[0]).toEqual([]);
});

test("an installed window shows no offer and keeps the workspace's figures without any action", async ({
    page,
}) => {
    await page.addInitScript(() =>
        Object.defineProperty(navigator, "standalone", { value: true }),
    );
    await supplyRegistration(page);
    await signedIn(page);
    await serveDays(page);
    await page.goto("/app/w/1/");
    await expect(plants(page)).toBeVisible();
    await expect.poll(async () => (await readCopy(page)).days).toBe(2);
    await expectNoRemovedTexts(page);
    await expect(page.locator("body")).toBeFocused();
    await page.reload();
    await expect(plants(page)).toBeVisible();
    await expectNoRemovedTexts(page);
});

test("a run reads a plant once, not again before its hour has passed and not while the window is hidden", async ({
    page,
}) => {
    await heldCopy(page, [
        heldPlantOf({ refreshedAt: null, attemptedAt: null }),
    ]);
    await supplyRegistration(page);
    const visibility = await controlVisibility(page);
    await signedIn(page);
    const requests = await serveDays(page);
    await page.goto("/app/w/1/");
    await expect(plants(page)).toBeVisible();
    await expect.poll(() => requests.length).toBe(1);
    await expect.poll(async () => (await readCopy(page)).days).toBe(2);
    await page.clock.fastForward(5 * minute);
    await page.clock.fastForward(50 * minute);
    expect(requests).toHaveLength(1);
    await visibility.hide();
    await page.clock.fastForward(10 * minute);
    expect(requests).toHaveLength(1);
    await visibility.show();
    await expect.poll(() => requests.length).toBe(2);
    const [first, second] = requests.map(({ at }) => at);
    expect((second ?? 0) - (first ?? 0)).toBeGreaterThanOrEqual(60 * minute);
});

async function readAgainWhileBusy(
    page: Page,
    context: BrowserContext,
    account: AccountState,
    tag: string,
) {
    await heldCopy(page, [
        heldPlantOf({ refreshedAt: null, attemptedAt: null }),
    ]);
    await supplyRegistration(page);
    await signedIn(page, account);
    const requests = await serveDays(page);
    await page.goto("/app/w/1/");
    await expect(plants(page)).toBeVisible();
    await expect.poll(() => requests.length).toBe(1);
    await expect.poll(async () => (await readCopy(page)).days).toBe(2);
    await expect.poll(() => refreshIdle(page)).toBe(true);
    const mine = await lockClient(page);
    const lock = await lockTaker(context);
    await lock.take();
    await expect.poll(lock.granted).toBe(1);
    account.current = { ...firstAccount, tag };
    await focusWindow(page);
    await expect.poll(() => lock.waitingFor(mine)).toBe(1);
    await page.clock.runFor(2_000);
    await lock.release();
    return requests;
}

test("the same session read again while the store is busy past its limit keeps the screen, and the next due read is sent", async ({
    page,
    context,
}) => {
    const account: AccountState = { current: firstAccount };
    const requests = await readAgainWhileBusy(page, context, account, "tag-a");
    await page.clock.fastForward(60 * minute);
    await expect.poll(() => requests.length).toBe(2);
    await expect(plants(page)).toBeVisible();
    await expect(
        page.getByRole("heading", { name: "Pyracast could not be opened" }),
    ).toHaveCount(0);
});

test("a changed session answered while the store is busy past its limit covers the application", async ({
    page,
    context,
}) => {
    const account: AccountState = { current: firstAccount };
    await readAgainWhileBusy(page, context, account, "tag-b");
    await expect(
        page.getByRole("heading", { name: "Pyracast could not be opened" }),
    ).toBeVisible();
    await expect(plants(page)).toHaveCount(0);
});

test("a signed-in start while another window holds the copy's lock waits for it and removes the other person's copy created meanwhile", async ({
    page,
    context,
}) => {
    const lock = await lockTaker(context);
    await lock.take();
    await expect.poll(lock.granted).toBe(1);
    await signedIn(page, { current: secondAccount });
    await page.goto("/app/w/1/", { waitUntil: "commit" });
    await pauseClock(page);
    const mine = await lockClient(page);
    await expect.poll(() => lock.waitingFor(mine)).toBe(1);
    await seedCopy(await context.newPage());
    await lock.release();
    await page.clock.resume();
    await expect(plants(page)).toBeVisible();
    expect(await readCopy(page)).toEqual({
        version: 1,
        plants: 0,
        days: 0,
        marks: [],
    });
});

test("a window hidden while its run judges the held plants marks no attempt and reads the plant once it is visible again", async ({
    page,
}) => {
    await heldCopy(page, [
        heldPlantOf({ refreshedAt: null, attemptedAt: null }),
    ]);
    await supplyRegistration(page);
    const visibility = await controlVisibility(page);
    await page.addInitScript(() => {
        const getAll = Object.getOwnPropertyDescriptor(
            IDBObjectStore.prototype,
            "getAll",
        )!.value as (
            this: IDBObjectStore,
            ...operands: unknown[]
        ) => IDBRequest;
        let judged = 0;
        IDBObjectStore.prototype.getAll = function (
            this: IDBObjectStore,
            ...operands: unknown[]
        ) {
            if (this.name === "plants" && this.transaction.mode === "readonly")
                judged += 1;
            if (judged === 2) {
                judged += 1;
                Object.assign(window, { pageHidden: true });
                document.dispatchEvent(new Event("visibilitychange"));
            }
            return getAll.apply(this, operands);
        } as IDBObjectStore["getAll"];
    });
    await signedIn(page);
    const requests = await serveDays(page);
    await page.goto("/app/w/1/");
    await expect(plants(page)).toBeVisible();
    await expect
        .poll(() => page.evaluate(() => document.visibilityState === "hidden"))
        .toBe(true);
    await expect.poll(() => refreshIdle(page)).toBe(true);
    expect(requests).toHaveLength(0);
    await visibility.show();
    await expect.poll(() => requests.length).toBe(1);
});

test("a refused days read stops every read for the time it names, at least five minutes", async ({
    page,
}) => {
    await heldCopy(page, [
        heldPlantOf({ refreshedAt: null, attemptedAt: null }),
    ]);
    await supplyRegistration(page);
    await signedIn(page);
    let refuse = true;
    const requests = await serveDays(page, () => (refuse ? 429 : daysAnswer()));
    await page.goto("/app/w/1/");
    await expect(plants(page)).toBeVisible();
    await expect.poll(() => requests.length).toBe(1);
    await expect
        .poll(async () => (await readCopy(page)).holder?.retryAt ?? 0)
        .toBeGreaterThanOrEqual((requests[0]?.at ?? Infinity) + 10 * minute);
    refuse = false;
    await page.clock.fastForward(5 * minute);
    await page.clock.fastForward(4 * minute);
    expect(requests).toHaveLength(1);
    await page.clock.fastForward(5 * minute);
    await expect.poll(() => requests.length).toBe(2);
    await expect.poll(async () => (await readCopy(page)).days).toBe(2);
});

test("a days read refused for the workspace removes its plants, one for a missing plant removes that plant, and the run goes on", async ({
    page,
}) => {
    const other = { tenant: 2, site: 13, plant: 23 };
    await heldCopy(page, [
        heldPlantOf({ refreshedAt: null, attemptedAt: null, openedAt: 2 }),
        heldPlantOf({
            ...other,
            workspace: "Second",
            refreshedAt: null,
            attemptedAt: null,
            openedAt: 1,
        }),
    ]);
    await supplyRegistration(page);
    await signedIn(page);
    await page.route("**/api/tenants/", (route) =>
        route.fulfill({
            json: paged([
                tenantRow({ id: 1, name: "Sunfield Energy", role: "admin" }),
                tenantRow({ id: 2, name: "Second", role: "viewer" }),
            ]),
        }),
    );
    const requests = await serveDays(page, (path) =>
        path.startsWith("/api/tenants/2/") ? 403 : 404,
    );
    await page.goto("/app/w/1/");
    await expect(plants(page)).toBeVisible();
    await expect.poll(() => requests.length).toBe(2);
    await expect.poll(async () => (await readCopy(page)).plants).toBe(0);
    expect(requests.map(({ path }) => path)).toEqual([
        "/api/tenants/1/regions/11/plants/21/days/",
        "/api/tenants/2/regions/13/plants/23/days/",
    ]);
});

test("a days read that fails ends the run and leaves the held days", async ({
    page,
}) => {
    const other = { tenant: 1, site: 12, plant: 22 };
    await seedCopy(page, {
        holder: holderOf({ confirmedAt: instant.getTime() }),
        plants: [
            heldPlantOf({ openedAt: 2, refreshedAt: 1, attemptedAt: 1 }),
            heldPlantOf({ ...other, openedAt: 1, refreshedAt: null }),
        ],
        days: [
            {
                ...plantKey,
                ...daysAnswer(0.5).forecast[0],
                kind: "forecast",
            },
        ],
    });
    await supplyRegistration(page);
    await signedIn(page);
    await page.route("**/api/tenants/1/sites/", (route) =>
        route.fulfill({
            json: paged([
                { ...region, plant, reminder: null },
                {
                    ...region,
                    id: 12,
                    plant: { ...plant, id: 22, region_id: 12 },
                    reminder: null,
                },
            ]),
        }),
    );
    const requests = await serveDays(page, () => 500);
    await page.goto("/app/w/1/");
    await expect(plants(page)).toBeVisible();
    await expect.poll(() => requests.length).toBe(1);
    await page.clock.fastForward(minute);
    expect(requests).toHaveLength(1);
    expect(await heldTotals(page)).toEqual([["forecast", "2026-11-11", 0.5]]);
    expect(await readCopy(page)).toMatchObject({ plants: 2 });
});

test("a plant opened a moment ago is read at once and is the most recently opened", async ({
    page,
}) => {
    const readAt = instant.getTime() - 20 * minute;
    await heldCopy(page, [
        heldPlantOf({ openedAt: 1, refreshedAt: readAt, attemptedAt: readAt }),
    ]);
    await supplyRegistration(page);
    await signedIn(page);
    const requests = await serveDays(page);
    await page.goto("/app/w/1/");
    await expect(plants(page)).toBeVisible();
    await page.clock.fastForward(minute);
    expect(requests).toHaveLength(0);
    await page
        .getByRole("button", { name: /East array|Antalya solar park/ })
        .click();
    await expect(plantHeading(page)).toBeVisible();
    await expect.poll(() => requests.length).toBe(1);
    const opened = (await readHeld(page)).plants.map(
        ({ openedAt }) => openedAt,
    );
    expect(opened).toHaveLength(1);
    expect(Number(opened[0])).toBeGreaterThanOrEqual(instant.getTime());
});

test("changed production on the plant's screen reads the plant once five minutes have passed since its last read, however often it changes", async ({
    page,
}) => {
    await heldCopy(page, [
        heldPlantOf({ refreshedAt: null, attemptedAt: null }),
    ]);
    await supplyRegistration(page);
    await signedIn(page);
    const requests = await serveDays(page);
    let total = 1;
    let productionReads = 0;
    await page.route(/\/plants\/21\/production\/\?/, (route) => {
        productionReads += 1;
        return route.fulfill({
            json: {
                configuration_id: 31,
                timezone: region.timezone,
                available_start_date: null,
                available_end_date: null,
                start_date: "2026-11-09",
                end_date: "2026-11-09",
                days: [],
                intervals: [],
                total,
            },
        });
    });
    await page.goto("/app/w/1/plants/11/production/");
    await expect(plantHeading(page)).toBeVisible();
    await expect.poll(() => requests.length).toBe(1);
    await expect.poll(() => productionReads).toBe(1);
    for (const next of [2, 3]) {
        total = next;
        await page.clock.fastForward(2 * minute);
    }
    expect(requests).toHaveLength(1);
    await page.clock.fastForward(2 * minute);
    await expect.poll(() => requests.length).toBe(2);
    await page.clock.fastForward(5 * minute);
    expect(requests).toHaveLength(2);
});

test("a reason to read that comes while a run goes on starts another run once that run ends", async ({
    page,
}) => {
    await heldCopy(page, [
        heldPlantOf({ refreshedAt: null, attemptedAt: null }),
    ]);
    await supplyRegistration(page);
    await signedIn(page);
    let reach!: () => void;
    const reached = new Promise<void>((resolve) => (reach = resolve));
    let release!: () => void;
    const released = new Promise<void>((resolve) => (release = resolve));
    let sent = 0;
    await page.route(daysPath, async (route) => {
        sent += 1;
        if (sent > 1) return route.fulfill({ json: daysAnswer() });
        reach();
        await released;
        await route.fulfill({
            status: 500,
            json: errorBody("busy", "Refused."),
        });
    });
    await page.goto("/app/w/1/");
    await reached;
    await page.clock.fastForward(6 * minute);
    release();
    await expect.poll(() => sent).toBe(2);
    await expect.poll(async () => (await readCopy(page)).days).toBe(2);
});

const twoPlantSites = (page: Page) =>
    page.route("**/api/tenants/1/sites/", (route) =>
        route.fulfill({
            json: paged([
                { ...region, plant, reminder: null },
                {
                    ...region,
                    id: 12,
                    plant: { ...plant, id: 22, region_id: 12 },
                    reminder: null,
                },
            ]),
        }),
    );

test("two windows of one browser run one refresh at a time", async ({
    page,
    context,
}) => {
    await heldCopy(page, [
        heldPlantOf({ openedAt: 2, refreshedAt: null, attemptedAt: null }),
        heldPlantOf({
            site: 12,
            plant: 22,
            openedAt: 1,
            refreshedAt: null,
            attemptedAt: null,
        }),
    ]);
    let release!: () => void;
    const released = new Promise<void>((resolve) => (release = resolve));
    const sent: string[] = [];
    const second = await context.newPage();
    for (const [name, tab] of [
        ["first", page],
        ["second", second],
    ] as const) {
        await supplyRegistration(tab);
        await signedIn(tab);
        await twoPlantSites(tab);
        await tab.route(daysPath, async (route) => {
            sent.push(`${name} ${new URL(route.request().url()).pathname}`);
            await released;
            await route.fulfill({ json: daysAnswer() });
        });
    }
    await page.goto("/app/w/1/");
    await expect
        .poll(() => sent)
        .toEqual(["first /api/tenants/1/regions/11/plants/21/days/"]);
    await second.goto("/app/w/1/plants/11/forecast/");
    await expect(plantHeading(second)).toBeVisible();
    await expect
        .poll(
            async () =>
                (await readHeld(page)).plants.find(({ plant }) => plant === 21)
                    ?.openedAt,
        )
        .toBeGreaterThanOrEqual(instant.getTime());
    release();
    await expect
        .poll(() => sent)
        .toEqual([
            "first /api/tenants/1/regions/11/plants/21/days/",
            "first /api/tenants/1/regions/12/plants/22/days/",
        ]);
    await expect.poll(async () => (await readCopy(page)).days).toBe(4);
});

test("a window whose refresh meets another window's run reads the plant on its screen once that run ends", async ({
    page,
    context,
}) => {
    const readAt = instant.getTime() - 20 * minute;
    await heldCopy(page, [
        heldPlantOf({ openedAt: 1, refreshedAt: readAt, attemptedAt: readAt }),
        heldPlantOf({
            site: 12,
            plant: 22,
            openedAt: 2,
            refreshedAt: null,
            attemptedAt: null,
        }),
    ]);
    let release!: () => void;
    const released = new Promise<void>((resolve) => (release = resolve));
    const sent: string[] = [];
    const second = await context.newPage();
    for (const [name, tab] of [
        ["first", page],
        ["second", second],
    ] as const) {
        await supplyRegistration(tab);
        await signedIn(tab);
        await twoPlantSites(tab);
        await tab.route(daysPath, async (route) => {
            sent.push(`${name} ${new URL(route.request().url()).pathname}`);
            await released;
            await route.fulfill({ json: daysAnswer() });
        });
    }
    await page.goto("/app/w/1/");
    await expect
        .poll(() => sent)
        .toEqual(["first /api/tenants/1/regions/12/plants/22/days/"]);
    await second.goto("/app/w/1/plants/11/forecast/");
    await expect(plantHeading(second)).toBeVisible();
    await expect
        .poll(
            async () =>
                (await readHeld(page)).plants.find(({ plant }) => plant === 21)
                    ?.openedAt,
        )
        .toBeGreaterThanOrEqual(instant.getTime());
    release();
    await expect
        .poll(() => sent)
        .toEqual([
            "first /api/tenants/1/regions/12/plants/22/days/",
            "second /api/tenants/1/regions/11/plants/21/days/",
        ]);
});

test("a workspace the workspace list leaves out loses its plants and days at once, also when the site list of the workspace on screen then fails", async ({
    page,
}) => {
    const readAt = instant.getTime();
    const omitted = { tenant: 2, site: 13, plant: 23 };
    const dayOf = (key: object) => ({
        ...key,
        ...daysAnswer().forecast[0],
        kind: "forecast",
    });
    await seedCopy(page, {
        holder: holderOf({ confirmedAt: readAt }),
        plants: [
            heldPlantOf({ refreshedAt: readAt, attemptedAt: readAt }),
            heldPlantOf({
                ...omitted,
                workspace: "Second",
                refreshedAt: readAt,
                attemptedAt: readAt,
            }),
        ],
        days: [dayOf(plantKey), dayOf(omitted)],
    });
    await supplyRegistration(page);
    await signedIn(page);
    await page.route("**/api/tenants/1/sites/", (route) =>
        route.fulfill({ status: 500, json: errorBody("busy", "Refused.") }),
    );
    await page.goto("/app/w/1/");
    const tenants = async () => {
        const { plants, days } = await readHeld(page);
        return [
            plants.map(({ tenant }) => tenant),
            days.map(({ tenant }) => tenant),
        ];
    };
    await expect.poll(tenants).toEqual([[1], [1]]);
});

test("a signed-in invitation page sends no request for the kept figures over an hour, and the workspace does", async ({
    page,
}) => {
    await heldCopy(page, [
        heldPlantOf({ refreshedAt: null, attemptedAt: null }),
    ]);
    await supplyRegistration(page);
    await signedIn(page);
    await page.route("**/api/invitations/preview/", (route) =>
        route.fulfill({ json: invitationPreview }),
    );
    const tenants = countRequests(page, "/api/tenants/");
    const requests = await serveDays(page);
    await page.goto("/app/invitation/#token=invite-secret");
    await expect(
        page.getByRole("button", { name: "Accept invitation" }),
    ).toBeVisible();
    for (let step = 0; step < 12; step += 1)
        await page.clock.fastForward(5 * minute);
    expect(tenants()).toBe(0);
    expect(requests).toEqual([]);
    await page.goto("/app/w/1/");
    await expect.poll(() => requests.length).toBe(1);
});

test("a window hidden while the refresh reads the workspace list sends no site list", async ({
    page,
}) => {
    const readAt = instant.getTime();
    await heldCopy(page, [
        heldPlantOf({ openedAt: 1, refreshedAt: readAt, attemptedAt: readAt }),
    ]);
    await supplyRegistration(page);
    const visibility = await controlVisibility(page);
    await signedIn(page);
    await serveDays(page);
    let holding = false;
    let reach!: () => void;
    const reached = new Promise<void>((resolve) => (reach = resolve));
    let release!: () => void;
    const released = new Promise<void>((resolve) => (release = resolve));
    await page.route("**/api/tenants/", async (route) => {
        if (holding) {
            reach();
            await released;
        }
        await route.fallback();
    });
    const sites = countRequests(page, "/api/tenants/1/sites/");
    await page.goto("/app/w/1/plants/11/forecast/");
    await expect(plantHeading(page)).toBeVisible();
    await expect
        .poll(async () => (await readHeld(page)).plants[0]?.openedAt)
        .toBeGreaterThanOrEqual(readAt);
    await expect.poll(() => refreshIdle(page)).toBe(true);
    await page.clock.fastForward(31_000);
    holding = true;
    const listed = sites();
    await page.evaluate(() => window.dispatchEvent(new Event("online")));
    await reached;
    await visibility.hide();
    release();
    await expect.poll(() => refreshIdle(page)).toBe(true);
    expect(sites()).toBe(listed);
});

test("a site list the screen read less than thirty seconds ago is not read again for the copy", async ({
    page,
}) => {
    await supplyRegistration(page);
    await signedIn(page);
    await serveDays(page);
    const sites = countRequests(page, "/api/tenants/1/sites/");
    await page.goto("/app/w/1/");
    await expect(plants(page)).toBeVisible();
    await expect.poll(async () => (await readCopy(page)).days).toBe(2);
    expect(sites()).toBe(1);
});

test("the store keeps eight plants: a ninth opened one removes one never opened before the least recently opened", async ({
    page,
}) => {
    await seedCopy(page, {
        holder: holderOf(),
        plants: [
            ...[1, 2, 3, 4, 5, 6, 7].map((site) =>
                heldPlantOf({ site, plant: site, openedAt: site }),
            ),
            heldPlantOf({ site: 8, plant: 8, openedAt: null }),
        ],
        days: [],
    });
    await loadStore(page);
    const open = (site: number) =>
        writeStore(
            page,
            "openPlant",
            owner,
            {
                tenant: 1,
                site,
                plant: site,
                name: `Plant ${site}`,
                workspace: "Sunfield Energy",
            },
            100 + site,
        );
    expect(await open(9)).toBe(true);
    const sites = async () =>
        (await readHeld(page)).plants.map(({ site }) => site);
    expect(await sites()).toEqual([1, 2, 3, 4, 5, 6, 7, 9]);
    expect(await open(10)).toBe(true);
    expect(await sites()).toEqual([2, 3, 4, 5, 6, 7, 9, 10]);
    expect(
        await writeStore(page, "settle", owner, {
            workspaces: [
                { tenant: 1, name: "Sunfield Energy" },
                { tenant: 2, name: "Second" },
            ],
            onScreen: {
                tenant: 2,
                plants: [{ tenant: 2, site: 11, plant: 11, name: "New" }],
            },
        }),
    ).toBe(true);
    expect(await sites()).toEqual([2, 3, 4, 5, 6, 7, 9, 10]);
    expect(
        await writeStore(page, "settle", owner, {
            workspaces: [{ tenant: 1, name: "Sunfield Energy" }],
            onScreen: {
                tenant: 1,
                plants: [2, 3].map((site) => ({
                    tenant: 1,
                    site,
                    plant: site,
                    name: `Plant ${site}`,
                })),
            },
        }),
    ).toBe(true);
    expect(await sites()).toEqual([2, 3]);
});

test("the store writes a plant's days only for the attempt it marked, under the holder's session, and replaces every day at once", async ({
    page,
}) => {
    await seedCopy(page, {
        holder: holderOf(),
        plants: [heldPlantOf()],
        days: [
            {
                ...plantKey,
                ...daysAnswer(0.5, "2026-11-01").forecast[0],
                kind: "forecast",
            },
        ],
    });
    await loadStore(page);
    const write = (as: object, attempt: number, total: number) =>
        writeStore(page, "writeDays", as, plantKey, attempt, daysAnswer(total));
    expect(await writeStore(page, "markAttempt", owner, plantKey, 10)).toBe(
        true,
    );
    expect(await writeStore(page, "markAttempt", owner, plantKey, 20)).toBe(
        true,
    );
    expect(await write(owner, 10, 1)).toBe(false);
    expect(await write({ ...owner, session: "tag-old" }, 20, 2)).toBe(false);
    expect(
        await writeStore(
            page,
            "writeDays",
            owner,
            { ...plantKey, plant: 99 },
            20,
            daysAnswer(3),
        ),
    ).toBe(false);
    expect(await heldTotals(page)).toEqual([["forecast", "2026-11-01", 0.5]]);
    expect(await write(owner, 20, 4)).toBe(true);
    expect(await heldTotals(page)).toEqual([
        ["forecast", "2026-11-11", 4],
        ["production", "2026-11-09", 1.2],
    ]);
});

for (const [path, sentences] of [
    [
        "/privacy/",
        [
            "Anyone who can open that browser on that device can read them without signing in.",
            "You can turn this off there in the account settings, under Open figures without a connection; a note that it is off then stays on that device.",
            "After 90 days without a sign-in on that device they are no longer shown",
        ],
    ],
    [
        "/tr/privacy/",
        [
            "O cihazda o tarayıcıyı açabilen herkes bu değerleri giriş yapmadan okuyabilir.",
            "Bunu o cihazda hesap ayarlarındaki Değerleri bağlantı olmadan aç seçeneğiyle kapatabilirsiniz; kapalı olduğunu belirten bir not o cihazda kalır.",
            "O cihazda 90 gün boyunca giriş yapılmazsa değerler artık gösterilmez",
        ],
    ],
] as const)
    test(`the privacy notice at ${path} says what the device keeps, who can read it and when it goes`, async ({
        page,
    }) => {
        await page.goto(path);
        for (const sentence of sentences)
            await expect(page.getByText(sentence)).toBeVisible();
    });

test("changed forecast_interval_minutes in /sites/ schedules a saved-pages refresh while honouring attemptGapMs", async ({
    page,
}) => {
    const readAt = instant.getTime() - 6 * minute;
    await heldCopy(page, [
        heldPlantOf({
            openedAt: readAt,
            refreshedAt: readAt,
            attemptedAt: readAt,
        }),
    ]);
    await supplyRegistration(page);
    await signedIn(page);
    let intervalMinutes: 15 | 60 = 60;
    const servedIntervals: (15 | 60)[] = [];
    await page.route("**/api/tenants/1/sites/", (route) => {
        const snapshot = intervalMinutes;
        servedIntervals.push(snapshot);
        return route.fulfill({
            json: paged([
                {
                    ...region,
                    plant: {
                        ...plant,
                        forecast_interval_minutes: snapshot,
                    },
                    reminder: null,
                },
            ]),
        });
    });
    const requests = await serveDays(page);
    await page.goto("/app/w/1/plants/11/settings/");
    await expect(plantHeading(page)).toBeVisible();
    await expect
        .poll(async () => (await readHeld(page)).plants[0]?.openedAt)
        .toBeGreaterThan(readAt);
    await expect.poll(() => refreshIdle(page)).toBe(true);
    // 6 min < 15 min on-screen refresh window -> no /days/ read yet.
    await page.clock.fastForward(minute);
    expect(requests).toHaveLength(0);

    // /sites/ now reports 15-minute forecast interval on next poll -> schedules /days/ refresh.
    intervalMinutes = 15;
    await page.clock.fastForward(2 * minute);
    await expect.poll(() => servedIntervals.includes(15)).toBe(true);
    await expect.poll(() => requests.length).toBe(1);
});

test("a saved-figures refresh that mounts after forecast_interval_minutes changed refreshes the held plant", async ({
    page,
}) => {
    const readAt = instant.getTime() - 6 * minute;
    await heldCopy(page, [
        heldPlantOf({
            openedAt: readAt,
            refreshedAt: readAt,
            attemptedAt: readAt,
            forecastInterval: 60,
        }),
    ]);
    await supplyRegistration(page, { late: true });
    await signedIn(page);
    await page.route("**/api/tenants/1/sites/", (route) =>
        route.fulfill({
            json: paged([
                {
                    ...region,
                    plant: {
                        ...plant,
                        forecast_interval_minutes: 15,
                    },
                    reminder: null,
                },
            ]),
        }),
    );
    const requests = await serveDays(page);
    await page.goto("/app/w/1/plants/11/settings/?view=configuration");
    await expect(plantHeading(page)).toBeVisible();
    await expect(page.getByLabel("Forecast period")).toHaveValue("15");

    // Mount the saved-figures refresh only after /sites/ already carries 15-minute interval.
    await page.evaluate(() =>
        (Reflect.get(window, "completeRegistration") as () => void)(),
    );
    await expect.poll(() => requests.length).toBe(1);
    await expect.poll(() => refreshIdle(page)).toBe(true);
    expect((await readHeld(page)).plants[0]?.forecastInterval).toBe(15);

    // Once the held copy records 15 minutes, no second /days/ read runs within the age window.
    await page.clock.fastForward(6 * minute);
    await expect.poll(() => refreshIdle(page)).toBe(true);
    expect(requests).toHaveLength(1);
});

test("a /days/ response started before a /sites/ forecast_interval_minutes change is discarded instead of written", async ({
    page,
}) => {
    await heldCopy(page, [
        heldPlantOf({
            openedAt: instant.getTime() - 2 * minute,
            refreshedAt: null,
            attemptedAt: null,
        }),
    ]);
    await supplyRegistration(page);
    await signedIn(page);
    let intervalMinutes: 15 | 60 = 60;
    await page.route("**/api/tenants/1/sites/", (route) =>
        route.fulfill({
            json: paged([
                {
                    ...region,
                    plant: {
                        ...plant,
                        forecast_interval_minutes: intervalMinutes,
                    },
                    reminder: null,
                },
            ]),
        }),
    );
    let releaseDays: (() => void) | undefined;
    const daysStarted = new Promise<void>((resolve) => {
        void page.route(
            "**/api/tenants/1/regions/11/plants/21/days/",
            async (route) => {
                resolve();
                await new Promise<void>((done) => {
                    releaseDays = done;
                });
                await route.fulfill({ json: daysAnswer() });
            },
        );
    });

    await page.goto("/app/w/1/plants/11/settings/?view=configuration");
    await expect(plantHeading(page)).toBeVisible();
    await daysStarted;

    // While the 60-minute /days/ read is in flight, /sites/ refreshes to 15 minutes.
    intervalMinutes = 15;
    await page.clock.fastForward(2 * minute);
    await expect
        .poll(() =>
            page
                .getByLabel("Forecast period")
                .inputValue()
                .catch(() => ""),
        )
        .toBe("15");

    // Release the stale 60-minute /days/ response: it must NOT be written into IndexedDB.
    releaseDays!();
    await expect.poll(() => refreshIdle(page)).toBe(true);
    expect((await readCopy(page)).days).toBe(0);
});

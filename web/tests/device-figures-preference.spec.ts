import { expect, test } from "./support/test";
import { standInDisplayMode } from "./support/display-mode";
import {
    daysAnswer,
    holderOf,
    onBlankPage,
    readCopy,
    seedCopy,
    supplyRegistration,
    workerClock,
} from "./support/saved-copy";
import { serveSession } from "./support/session";
import { mockApi } from "./support/workspace";

const setting = "Keep the latest figures on this device (open offline)";

test("a phone browser tab clears its old copy and keeps figures only after opting in", async ({
    page,
}) => {
    await page.setViewportSize({ width: 390, height: 844 });
    await seedCopy(page);
    await supplyRegistration(page);
    await serveSession(page, await mockApi(page));
    await page.route("**/api/tenants/1/regions/11/plants/21/days/**", (route) =>
        route.fulfill({ json: daysAnswer() }),
    );
    await page.goto("/app/account/");
    const control = page.getByRole("checkbox", { name: setting });
    await expect(control).toBeVisible();
    await expect(control).not.toBeChecked();
    expect(await readCopy(page)).toMatchObject({
        holder: undefined,
        plants: 0,
        days: 0,
        marks: [],
    });
    await control.click();
    await expect(control).toBeChecked();
    await expect
        .poll(async () => (await readCopy(page)).marks)
        .toEqual([["on", 1]]);
    await page.reload();
    await expect(control).toBeChecked();
    await control.click();
    await expect
        .poll(async () => (await readCopy(page)).marks)
        .toEqual([["off", 1]]);
    await page.reload();
    await expect(control).not.toBeChecked();
});

for (const ios of [false, true]) {
    test(`a phone installed app starts with device figures on (${ios ? "iOS" : "display mode"})`, async ({
        page,
    }) => {
        await page.setViewportSize({ width: 390, height: 844 });
        if (ios) {
            await page.addInitScript(() =>
                Object.defineProperty(navigator, "standalone", { value: true }),
            );
        } else {
            await standInDisplayMode(page, "standalone");
        }
        await supplyRegistration(page);
        await serveSession(page, await mockApi(page));
        await page.route(
            "**/api/tenants/1/regions/11/plants/21/days/**",
            (route) => route.fulfill({ json: daysAnswer() }),
        );
        await page.goto("/app/account/");
        await expect(
            page.getByRole("checkbox", { name: setting }),
        ).toBeChecked();
        await expect
            .poll(async () => (await readCopy(page)).holder)
            .toMatchObject({
                user: 1,
                installed: true,
                active: true,
            });
        expect((await readCopy(page)).marks).toEqual([]);
    });
}

test.describe("the offline worker", () => {
    test.use({ serviceWorkers: "allow" });

    for (const mode of [
        "legacy tab",
        "opted-in tab",
        "installed app",
    ] as const) {
        test(`a cold offline launch respects the device choice (${mode})`, async ({
            page,
            context,
        }) => {
            await page.setViewportSize({ width: 390, height: 844 });
            if (mode === "installed app")
                await standInDisplayMode(page, "standalone");
            await onBlankPage(page);
            await page.evaluate(async () => {
                const registration =
                    await navigator.serviceWorker.register("/app/sw.js");
                if (registration.active?.state === "activated") return;
                const worker =
                    registration.installing ??
                    registration.waiting ??
                    registration.active;
                if (!worker)
                    throw new Error("The offline worker was not installed.");
                await new Promise<void>((resolve, reject) => {
                    worker.addEventListener("statechange", () => {
                        if (worker.state === "activated") resolve();
                        if (worker.state === "redundant")
                            reject(
                                new Error("The offline worker was replaced."),
                            );
                    });
                });
            });
            await seedCopy(page, {
                holder: holderOf({ confirmedAt: await workerClock(page) }),
                marks: mode === "opted-in tab" ? [["on", 1]] : [],
            });
            await context.setOffline(true);
            expect((await page.goto("/app/"))?.status()).toBe(503);
            if (mode === "legacy tab") {
                await expect(
                    page.getByRole("heading", {
                        name: "Pyracast cannot be reached",
                    }),
                ).toBeVisible();
                await expect
                    .poll(async () => (await readCopy(page)).days)
                    .toBe(0);
                await expect(
                    page.getByRole("link", { name: "East array" }),
                ).toBeHidden();
            } else {
                await expect(
                    page.getByRole("link", { name: "East array" }),
                ).toBeVisible();
                expect((await readCopy(page)).plants).toBe(1);
            }
        });
    }
});

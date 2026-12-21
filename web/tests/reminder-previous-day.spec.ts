import { accessibilityViolations } from "./support/accessibility";
import { plantPath } from "./support/forecast-series";
import { expect, test, type Page } from "./support/test";
import {
    paged,
    reminderApi,
    sessionIdentity,
    tenantRow,
} from "./support/workspace";

test.use({ locale: "en-US" });

const labels = {
    en: {
        line: "Sends the forecast made yesterday",
        email: "Forecast email",
        views: ["Forecast email", "Technical details", "Licence and sales"],
        times: "Send times",
        enabled: "Send forecast email for this plant",
        time: "Send time ",
        remove: "Remove send time 1",
        language: "Email language",
        recipients: "Recipients",
        count: "2 recipients",
        on: "On",
        save: "Save",
        review: "Show these addresses to every recipient?",
        confirm: "Save and show addresses",
    },
    tr: {
        line: "Dün hazırlanan tahmin gönderilir",
        email: "Tahmin e-postası",
        views: ["Tahmin e-postası", "Teknik bilgiler", "Lisans ve satış"],
        times: "Gönderim saatleri",
        enabled: "Bu santral için tahmin e-postası gönder",
        time: "Gönderim saati ",
        remove: "Gönderim saatini kaldır: 1",
        language: "E-posta dili",
        recipients: "Alıcılar",
        count: "2 alıcı",
        on: "Açık",
        save: "Kaydet",
        review: "Bu adresler her alıcıya gösterilsin mi?",
        confirm: "Kaydet ve adresleri göster",
    },
};

async function noOverflow(page: Page) {
    expect(
        await page.evaluate(() => document.documentElement.scrollWidth),
    ).toBeLessThanOrEqual(await page.evaluate(() => window.innerWidth));
}

function scheduleRequests(page: Page) {
    const previews: Record<string, unknown>[] = [];
    const saves: Record<string, unknown>[] = [];
    page.on("request", (request) => {
        if (
            request.method() === "POST" &&
            request.url().endsWith("/reminders/preview/")
        )
            previews.push(request.postDataJSON());
        if (request.method() === "PUT" && request.url().endsWith("/reminders/"))
            saves.push(request.postDataJSON());
    });
    return { previews, saves };
}

for (const language of ["en", "tr"] as const) {
    const words = labels[language];
    for (const role of ["admin", "viewer"] as const) {
        test(`plant settings open technical details and offer three views for a ${role} in ${language}`, async ({
            page,
        }) => {
            const { account } = await reminderApi(page, {
                viewer: () => role === "viewer",
            });
            await page.route("**/api/session/", (route) =>
                route.fulfill({
                    json: { ...sessionIdentity(account.current), language },
                }),
            );
            await page.route("**/api/tenants/", (route) =>
                route.fulfill({
                    json: paged([
                        tenantRow({ id: 1, name: "Sunfield Energy", role }),
                    ]),
                }),
            );
            const updateRequests: string[] = [];
            page.on("request", (request) => {
                if (request.url().endsWith("/collection-schedule/"))
                    updateRequests.push(request.url());
            });
            await page.setViewportSize({ width: 390, height: 844 });
            await page.goto(`${plantPath}/settings/?view=collection`);
            const views = page.getByRole("navigation").filter({
                has: page.getByRole("button", {
                    name: words.email,
                    exact: true,
                }),
            });
            await expect(views.getByRole("button")).toHaveText(words.views);
            await expect(
                page.getByRole("heading", {
                    name: words.views[0],
                    exact: true,
                }),
            ).toHaveClass(/sr-only/);
            expect(updateRequests).toEqual([]);
            await noOverflow(page);
        });
    }

    test(`an administrator sees the forecast day update as a time is edited in ${language}`, async ({
        page,
    }) => {
        const { account } = await reminderApi(page, {
            enabled: true,
            times: ["08:00", "09:00"],
        });
        await page.route("**/api/session/", (route) =>
            route.fulfill({
                json: { ...sessionIdentity(account.current), language },
            }),
        );
        await page.setViewportSize({ width: 390, height: 844 });
        await page.goto(`${plantPath}/settings/?view=reminders`);
        const first = page.getByLabel(words.time + "1", { exact: true });
        const second = page.getByLabel(words.time + "2", { exact: true });
        const line = page.getByText(words.line, { exact: true });
        const remove = page.getByRole("button", {
            name: words.remove,
            exact: true,
        });
        await expect(line).toHaveCount(1);
        await expect(first).toHaveAccessibleDescription(words.line);
        await expect(second).toHaveAccessibleDescription("");
        const inputBox = (await first.boundingBox())!;
        const removeBox = (await remove.boundingBox())!;
        const lineBox = (await line.boundingBox())!;
        expect(removeBox.y).toBeLessThan(inputBox.y + inputBox.height);
        expect(lineBox.y).toBeGreaterThanOrEqual(
            Math.max(
                inputBox.y + inputBox.height,
                removeBox.y + removeBox.height,
            ),
        );
        for (const value of ["09:00", "08:40", "08:45", ""]) {
            await first.fill(value);
            await expect(line).toHaveCount(0);
        }
        await first.fill("07:30");
        await expect(first).toHaveValue("07:30");
        await expect(line).toHaveCount(1);
        await second.fill("08:00");
        await expect(line).toHaveCount(2);
        await remove.click();
        await expect(line).toHaveCount(1);
        await expect(line.getByRole("link")).toHaveCount(0);
        await expect(first).toBeFocused();
        await noOverflow(page);
        await page.setViewportSize({ width: 320, height: 844 });
        await noOverflow(page);
        expect(await accessibilityViolations(page)).toEqual([]);
        await page.setViewportSize({ width: 1440, height: 900 });
        await expect(first).toHaveAccessibleDescription(words.line);
        await page.getByLabel(words.enabled).uncheck();
        await expect(line).toHaveCount(0);
        await expect(first).toHaveAccessibleDescription("");
    });

    test(`native time inputs store and send 24-hour HH:MM values in ${language}`, async ({
        page,
    }) => {
        const { account } = await reminderApi(page, {
            enabled: true,
            hidden: false,
            morningUpdate: "10:00",
            times: ["08:00", "01:00", "13:00", "23:00", "05:00"],
        });
        await page.route("**/api/session/", (route) =>
            route.fulfill({
                json: { ...sessionIdentity(account.current), language },
            }),
        );
        const { previews, saves } = scheduleRequests(page);
        await page.setViewportSize({ width: 390, height: 844 });
        const loaded = page.waitForResponse(
            (response) =>
                response.request().method() === "GET" &&
                response.url().endsWith("/reminders/"),
        );
        await page.goto(`${plantPath}/settings/`);
        const original = await (await loaded).json();
        const group = page.getByRole("group", {
            name: words.times,
            exact: true,
        });
        const time = (index: number) =>
            group.getByLabel(words.time + index, { exact: true });
        const first = time(1);
        await expect(first).toHaveAttribute("type", "time");
        await first.fill("09:15");
        await expect(first).toHaveValue("09:15");
        await expect(first).toHaveAccessibleDescription(words.line);

        await time(2).fill("00:00");
        await time(3).fill("13:05");
        await time(4).fill("23:59");
        await time(5).fill("");
        await expect(group.getByText(words.line, { exact: true })).toHaveCount(
            2,
        );

        await page
            .getByRole("button", { name: words.save, exact: true })
            .click();
        const dialog = page.getByRole("dialog", {
            name: words.review,
            exact: true,
        });
        await expect(dialog).toBeVisible();
        expect(previews).toEqual([
            expect.objectContaining({
                times: ["09:15", "00:00", "13:05", "23:59"],
                expected_revision: 0,
                expected_member_set: original.member_set,
            }),
        ]);
        expect(saves).toEqual([]);
        await dialog
            .getByRole("button", { name: words.confirm, exact: true })
            .click();
        await expect(dialog).toHaveCount(0);
        expect(saves).toEqual([
            { ...previews[0], disclosure: expect.any(String) },
        ]);
        await expect(first).toHaveValue("00:00");
        await expect(time(2)).toHaveValue("09:15");
    });

    test(`a member reads the enabled email schedule as text in ${language}`, async ({
        page,
    }) => {
        const { account } = await reminderApi(page, {
            enabled: true,
            times: ["08:00", "09:00"],
            recipients: ["one@example.test", "two@example.test"],
            viewer: () => true,
        });
        await page.route("**/api/session/", (route) =>
            route.fulfill({
                json: { ...sessionIdentity(account.current), language },
            }),
        );
        await page.route("**/api/tenants/", (route) =>
            route.fulfill({
                json: paged([
                    tenantRow({
                        id: 1,
                        name: "Sunfield Energy",
                        role: "viewer",
                    }),
                ]),
            }),
        );
        await page.setViewportSize({ width: 390, height: 844 });
        await page.goto(`${plantPath}/settings/?view=reminders`);
        const panel = page.locator("section.panel").filter({
            has: page.getByRole("heading", { name: words.email, exact: true }),
        });
        for (const value of [
            words.on,
            words.times,
            words.language,
            "English",
            words.recipients,
            words.count,
        ]) {
            await expect(panel.getByText(value, { exact: true })).toBeVisible();
        }
        const early = panel.getByRole("listitem").filter({
            has: page.getByText("08:00", { exact: true }),
        });
        const later = panel.getByRole("listitem").filter({
            has: page.getByText("09:00", { exact: true }),
        });
        await expect(early.getByText("08:00", { exact: true })).toBeVisible();
        await expect(
            early.getByText(words.line, { exact: true }),
        ).toBeVisible();
        await expect(later.getByText("09:00", { exact: true })).toBeVisible();
        await expect(later.getByText(words.line, { exact: true })).toHaveCount(
            0,
        );
        await expect(panel.locator("input, select, button")).toHaveCount(0);
        await expect(panel.getByText(words.line).getByRole("link")).toHaveCount(
            0,
        );
        await noOverflow(page);
        await page.setViewportSize({ width: 320, height: 844 });
        await noOverflow(page);
        expect(await accessibilityViolations(page)).toEqual([]);
        await page.setViewportSize({ width: 1440, height: 900 });
        await expect(panel.getByText(words.line)).toBeVisible();
    });
}

test("an administrator starts with one 09:00 send time and email off", async ({
    page,
}) => {
    await reminderApi(page, { unsaved: true });
    await page.goto(`${plantPath}/settings/?view=reminders`);
    await expect(page.getByLabel(labels.en.enabled)).not.toBeChecked();
    await expect(
        page.getByRole("textbox", { name: /^Send time \d+$/ }),
    ).toHaveCount(1);
    await expect(
        page.getByRole("textbox", { name: "Send time 1", exact: true }),
    ).toHaveValue("09:00");
});

test("the previous-day hint requires a morning update", async ({ page }) => {
    await reminderApi(page, {
        enabled: true,
        times: ["08:00"],
        morningUpdate: null,
    });
    await page.goto(`${plantPath}/settings/?view=reminders`);
    await expect(page.getByLabel("Send time 1", { exact: true })).toHaveValue(
        "08:00",
    );
    await expect(page.getByText(labels.en.line, { exact: true })).toHaveCount(
        0,
    );
});

test("the time editor offers another row only below the daily limit", async ({
    page,
}) => {
    await reminderApi(page, {
        enabled: true,
        times: Array.from({ length: 10 }, (_, index) => `0${index}:00`),
    });
    await page.goto(`${plantPath}/settings/?view=reminders`);
    await expect(
        page.getByLabel("Send time 10", { exact: true }),
    ).toBeVisible();
    const add = page.getByRole("button", { name: "Add time", exact: true });
    await expect(add).toHaveCount(0);
    await page
        .getByRole("button", { name: "Remove send time 10", exact: true })
        .click();
    await expect(add).toBeVisible();
});

for (const [state, times] of [
    ["never saved", undefined],
    ["saved empty", []],
    ["saved off", ["08:00"]],
] as const) {
    test(`a member sees no settings summary with email ${state}`, async ({
        page,
    }) => {
        await reminderApi(page, {
            unsaved: times === undefined,
            times: times && [...times],
            viewer: () => true,
        });
        await page.route("**/api/tenants/", (route) =>
            route.fulfill({
                json: paged([
                    tenantRow({
                        id: 1,
                        name: "Sunfield Energy",
                        role: "viewer",
                    }),
                ]),
            }),
        );
        await page.goto(`${plantPath}/settings/?view=reminders`);
        const email = page.getByRole("region", {
            name: labels.en.email,
            exact: true,
        });
        await expect(email.getByRole("status")).toHaveText(
            times === undefined
                ? "No email has been scheduled yet."
                : /^Last email: Sent /,
        );
        await expect(
            email.getByRole("heading", { name: labels.en.email, exact: true }),
        ).toBeVisible();
        await expect(email.getByText("Off", { exact: true })).toBeVisible();
        await expect(
            page.locator("summary", { hasText: /^Forecast email history$/ }),
        ).toBeVisible();
        for (const label of [
            labels.en.times,
            labels.en.language,
            labels.en.recipients,
        ]) {
            await expect(email.getByText(label, { exact: true })).toHaveCount(
                0,
            );
        }
        await expect(email.locator("input, select, button")).toHaveCount(0);
    });
}

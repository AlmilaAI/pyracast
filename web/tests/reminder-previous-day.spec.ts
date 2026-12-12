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
        views: [
            "Technical details",
            "Licence and sales",
            "Location",
            "Forecast email",
        ],
        times: "Send times",
        enabled: "Send forecast email for this plant",
        time: "Send time ",
        remove: "Remove send time 1",
        language: "Email language",
        recipients: "Recipients",
        count: "2 recipients",
        on: "On",
        example: "24-hour time, for example 09:15",
        correction: "Enter a time from 0:00 to 23:59, for example 9:15.",
        save: "Save",
        review: "Show these addresses to every recipient?",
        confirm: "Save and show addresses",
    },
    tr: {
        line: "Dün hazırlanan tahmin gönderilir",
        email: "Tahmin e-postası",
        views: [
            "Teknik bilgiler",
            "Lisans ve satış",
            "Konum",
            "Tahmin e-postası",
        ],
        times: "Gönderim saatleri",
        enabled: "Bu santral için tahmin e-postası gönder",
        time: "Gönderim saati ",
        remove: "Gönderim saatini kaldır: 1",
        language: "E-posta dili",
        recipients: "Alıcılar",
        count: "2 alıcı",
        on: "Açık",
        example: "24 saat biçimi, örneğin 09:15",
        correction: "0:00 ile 23:59 arasında bir saat girin, örneğin 9:15.",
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
            ).toBeVisible();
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
        await expect(first).toHaveAccessibleDescription(
            `${words.example} ${words.line}`,
        );
        await expect(second).toHaveAccessibleDescription(words.example);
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
        await first.fill("");
        await first.pressSequentially("7:30");
        await expect(first).toHaveValue("7:30");
        await expect(first).toBeFocused();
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
        await expect(first).toHaveAccessibleDescription(
            `${words.example} ${words.line}`,
        );
        await page.getByLabel(words.enabled).uncheck();
        await expect(line).toHaveCount(0);
        await expect(first).toHaveAccessibleDescription(words.example);
    });

    test(`typed and pasted local send times are padded on blur and Enter in ${language}`, async ({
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
        await page.goto(`${plantPath}/settings/?view=reminders`);
        const original = await (await loaded).json();
        const group = page.getByRole("group", {
            name: words.times,
            exact: true,
        });
        const time = (index: number) =>
            group.getByLabel(words.time + index, { exact: true });
        const first = time(1);
        await expect(first).toHaveAttribute("type", "text");
        await expect(first).toHaveAttribute("autocomplete", "off");
        await expect(
            group.getByText(words.example, { exact: true }),
        ).toHaveCount(1);
        await first.fill("");
        await first.pressSequentially(" 9:15 ");
        await expect(first).toHaveValue(" 9:15 ");
        await expect(first).toHaveAccessibleDescription(
            `${words.example} ${words.line}`,
        );
        await first.press("Tab");
        await expect(first).toHaveValue("09:15");

        await time(2).fill("00:00");
        await time(3).fill("13:05");
        await time(4).fill("23:59");
        await time(5).fill("   ");
        await expect(group.getByText(words.line, { exact: true })).toHaveCount(
            2,
        );

        await page
            .context()
            .grantPermissions(["clipboard-read", "clipboard-write"]);
        await page.evaluate(() => navigator.clipboard.writeText("9:15"));
        await first.fill("");
        await first.press("ControlOrMeta+v");
        await expect(first).toBeFocused();
        await expect(first).toHaveValue("9:15");
        await first.press("Enter");
        const dialog = page.getByRole("dialog", {
            name: words.review,
            exact: true,
        });
        await expect(dialog).toBeVisible();
        await expect(first).toHaveValue("09:15");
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
        await expect(
            group.getByText(words.example, { exact: true }),
        ).toBeVisible();
    });

    test(`invalid local send times keep the draft and use the ${language} app correction`, async ({
        page,
    }) => {
        const hidden = language === "tr";
        const { account } = await reminderApi(page, {
            enabled: true,
            hidden,
            times: ["08:00", "09:00"],
        });
        await page.route("**/api/session/", (route) =>
            route.fulfill({
                json: { ...sessionIdentity(account.current), language },
            }),
        );
        const { previews, saves } = scheduleRequests(page);
        await page.setViewportSize({ width: 390, height: 844 });
        await page.goto(`${plantPath}/settings/?view=reminders`);
        const first = page.getByRole("textbox", {
            name: words.time + "1",
            exact: true,
        });
        const second = page.getByRole("textbox", {
            name: words.time + "2",
            exact: true,
        });
        const save = page.getByRole("button", {
            name: words.save,
            exact: true,
        });
        await first.fill("24:00");
        await second.fill("9:60");
        await save.click();
        await expect(first).toBeFocused();
        await expect(first).toHaveValue("24:00");
        await expect(first).toHaveAccessibleDescription(
            `${words.example} ${words.correction}`,
        );
        await expect(
            page.getByText(words.correction, { exact: true }).first(),
        ).toBeVisible();
        expect(previews).toEqual([]);
        expect(saves).toEqual([]);
        await first.clear();
        await expect(first).toHaveAccessibleDescription(words.example);
        await save.click();
        await expect(second).toBeFocused();
        await expect(second).toHaveValue("9:60");
        await expect(second).toHaveAccessibleDescription(
            `${words.example} ${words.correction}`,
        );
        await second.fill("9:");
        await second.press("Enter");
        await expect(second).toBeFocused();
        await expect(second).toHaveValue("9:");
        await expect(second).toHaveAccessibleDescription(
            `${words.example} ${words.correction}`,
        );
        expect(previews).toEqual([]);
        expect(saves).toEqual([]);

        await second.fill("9:15");
        await expect(
            page.getByText(words.correction, { exact: true }),
        ).toHaveCount(0);
        await second.press("Enter");
        if (!hidden) {
            const dialog = page.getByRole("dialog", {
                name: words.review,
                exact: true,
            });
            await expect(dialog).toBeVisible();
            expect(previews).toEqual([
                expect.objectContaining({
                    times: ["09:15"],
                    expected_revision: 0,
                }),
            ]);
            await dialog
                .getByRole("button", { name: words.confirm, exact: true })
                .click();
        } else expect(previews).toEqual([]);
        await expect
            .poll(() => saves)
            .toEqual([
                expect.objectContaining({
                    times: ["09:15"],
                    expected_revision: 0,
                }),
            ]);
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

test("a new send time shows its correction only after submission", async ({
    page,
}) => {
    await reminderApi(page, { enabled: true, times: ["09:00"] });
    await page.goto(`${plantPath}/settings/?view=reminders`);
    const first = page.getByLabel("Send time 1", { exact: true });
    const save = page.getByRole("button", { name: "Save", exact: true });
    const add = page.getByRole("button", { name: "Add time", exact: true });
    const correction = page.getByText(labels.en.correction, { exact: true });
    await first.fill("24:00");
    await save.click();
    await expect(correction).toHaveCount(1);

    await add.click();
    const second = page.getByLabel("Send time 2", { exact: true });
    await expect(second).toBeFocused();
    await second.pressSequentially("1");
    await expect(correction).toHaveCount(1);
    await second.press("Tab");
    await expect(correction).toHaveCount(1);
    await save.click();
    await expect(first).toBeFocused();
    await expect(correction).toHaveCount(2);

    await second.fill("13:05");
    await expect(correction).toHaveCount(1);
    await second.fill("1");
    await expect(correction).toHaveCount(1);

    await second.press("Enter");
    await expect(correction).toHaveCount(2);
    await page
        .getByRole("button", { name: "Remove send time 2", exact: true })
        .click();
    await add.click();
    await second.pressSequentially("1");
    await expect(correction).toHaveCount(1);
});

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

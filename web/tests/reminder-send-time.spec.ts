import { accessibilityViolations } from "./support/accessibility";
import { plantPath } from "./support/forecast-series";
import { expect, test, type Page } from "./support/test";
import {
    paged,
    plant,
    region,
    reminderApi,
    sessionIdentity,
    tenantRow,
    unlicensed800KwUnits,
} from "./support/workspace";

test.use({ locale: "en-US" });

const labels = {
    en: {
        line: "At your chosen time, 09:00, and again if the forecast changes noticeably.",
        lineAlone: (time: string) => `At your chosen time, ${time}`,
        time: "Send time",
        next: "Next email: tomorrow 09:00",
        none: "Do not send again",
        untilPlan: "Send again until the plan is due (15:30)",
        untilTime: "Send again until 15:30",
        allDay: "Send again until 20:00, also for today's remaining hours",
        deadlines: "Bids close at 12:30, the plan at 15:30.",
        dayChanges: "The forecast updates as weather and plant records change.",
        planCloses: "The plan closes at 15:30.",
        planFiler:
            "If someone else prepares the bids or the plan, add their address too.",
        noMore: "Nothing is sent again after the time you chose.",
        now: "This time has passed today; today's email leaves when you save.",
        save: "Save",
        email: "Forecast email",
        views: ["Forecast email", "Technical details", "Licence and sales"],
        enabled: "Send forecast email for this plant",
        language: "Email language",
        recipients: "Recipients",
        count: "2 recipients",
        on: "On",
    },
    tr: {
        line: "Seçtiğiniz saat 09:00. Tahmin belirgin değişirse yeniden gönderilir.",
        lineAlone: (time: string) => `Seçtiğiniz saat ${time}`,
        time: "Gönderim saati",
        next: "Sıradaki e-posta: yarın 09:00",
        none: "Tekrar gönderilmesin",
        untilPlan: "KGÜP saatine kadar tekrar gönderilsin (15:30)",
        untilTime: "15:30'a kadar tekrar gönderilsin",
        allDay: "20:00'ye kadar tekrar gönderilsin, bugünün kalan saatleri için de",
        deadlines: "Teklifler 12:30'da, KGÜP 15:30'da kapanır.",
        dayChanges:
            "Hava tahmini ve santral kayıtları değiştikçe tahmin güncellenir.",
        planCloses: "KGÜP 15:30'da kapanır.",
        planFiler:
            "Teklifi veya KGÜP'ü başkası hazırlıyorsa onun adresini de ekleyin.",
        noMore: "Seçtiğiniz saatten sonra tekrar gönderilmez.",
        now: "Bu saat bugün geçti; bugünkü e-posta kaydedince gider.",
        save: "Kaydet",
        email: "Tahmin e-postası",
        views: ["Tahmin e-postası", "Teknik bilgiler", "Lisans ve satış"],
        enabled: "Bu santral için tahmin e-postası gönder",
        language: "E-posta dili",
        recipients: "Alıcılar",
        count: "2 alıcı",
        on: "Açık",
    },
};

const at = (clock: string) => `2026-06-01T${clock}:00+03:00`;

async function noOverflow(page: Page) {
    expect(
        await page.evaluate(() => document.documentElement.scrollWidth),
    ).toBeLessThanOrEqual(await page.evaluate(() => window.innerWidth));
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

    test(`an administrator chooses the send time and the updates in ${language}`, async ({
        page,
    }) => {
        await page.clock.setFixedTime(at("10:00"));
        const { account } = await reminderApi(page, {
            enabled: true,
            nextSendAt: "2026-06-02T06:00:00Z",
        });
        await page.route("**/api/session/", (route) =>
            route.fulfill({
                json: { ...sessionIdentity(account.current), language },
            }),
        );
        await page.setViewportSize({ width: 320, height: 844 });
        await page.goto(`${plantPath}/settings/?view=reminders`);
        const time = page.getByLabel(words.time, { exact: true });
        const none = page.getByLabel(words.none, { exact: true });
        const plan = page.getByRole("radio", { name: words.untilPlan });
        await expect(time).toHaveValue("09:00");
        await expect(time.locator("option")).toHaveCount(23);
        await expect(time).toHaveAccessibleDescription(words.next);
        await expect(plan).toBeChecked();
        await expect(page.getByText(words.deadlines)).toHaveCount(0);

        await time.selectOption("14:00");
        await none.check();

        await expect(page.getByText(words.next)).toHaveCount(0);
        await expect(page.getByText(words.deadlines)).toBeVisible();
        await expect(page.getByText(words.noMore)).toHaveCount(0);
        await noOverflow(page);
        expect(await accessibilityViolations(page)).toEqual([]);
        const saved = page.waitForRequest(
            (request) =>
                request.method() === "PUT" &&
                request.url().endsWith("/reminders/"),
        );
        await page
            .getByRole("button", { name: words.save, exact: true })
            .click();
        expect((await saved).postDataJSON()).toMatchObject({
            send_time: "14:00",
            updates: "none",
        });
        await expect(time).toHaveValue("14:00");
        await expect(none).toBeChecked();

        await time.selectOption("15:30");
        await expect(page.getByText(words.noMore)).toBeVisible();
    });

    test(`an administrator asks for updates throughout the day in ${language}`, async ({
        page,
    }) => {
        await page.clock.setFixedTime(at("10:00"));
        const { account } = await reminderApi(page, { enabled: true });
        await page.route("**/api/session/", (route) =>
            route.fulfill({
                json: { ...sessionIdentity(account.current), language },
            }),
        );
        await page.setViewportSize({ width: 320, height: 844 });
        await page.goto(`${plantPath}/settings/?view=reminders`);
        const time = page.getByLabel(words.time, { exact: true });
        const day = page.getByRole("radio", { name: words.allDay });

        await day.check();
        await time.selectOption("16:00");

        await expect(page.getByText(words.noMore)).toHaveCount(1);
        await expect(day).toHaveAccessibleName(words.allDay);
        await expect(page.getByText(words.dayChanges)).toHaveCount(0);
        await expect(
            page.getByText(
                language === "en"
                    ? "If the forecast changes significantly"
                    : "Tahmin belirgin değişirse",
                { exact: true },
            ),
        ).toBeVisible();
        await noOverflow(page);
        expect(await accessibilityViolations(page)).toEqual([]);
        const saved = page.waitForRequest(
            (request) =>
                request.method() === "PUT" &&
                request.url().endsWith("/reminders/"),
        );
        await page
            .getByRole("button", { name: words.save, exact: true })
            .click();
        expect((await saved).postDataJSON()).toMatchObject({
            send_time: "16:00",
            updates: "day",
        });
        await expect(day).toBeChecked();
        await time.selectOption("20:00");
        await expect(page.getByText(words.noMore)).toHaveCount(2);
    });

    test(`a plant that cannot sell reads the plan's hour alone in ${language}`, async ({
        page,
    }) => {
        const { account } = await reminderApi(page, {
            enabled: true,
            sendTime: "14:00",
        });
        await page.route("**/api/session/", (route) =>
            route.fulfill({
                json: { ...sessionIdentity(account.current), language },
            }),
        );
        await page.route("**/api/tenants/1/sites/", (route) =>
            route.fulfill({
                json: paged([
                    {
                        ...region,
                        plant: {
                            ...plant,
                            display_units: unlicensed800KwUnits,
                        },
                        reminder: null,
                    },
                ]),
            }),
        );
        await page.goto(`${plantPath}/settings/?view=reminders`);
        await expect(page.getByText(words.planCloses)).toBeVisible();
        await expect(page.getByText(words.deadlines)).toHaveCount(0);
    });

    test(`the settings ask for whoever files the plan until a second person gets the email in ${language}`, async ({
        page,
    }) => {
        const { account } = await reminderApi(page, { enabled: true });
        await page.route("**/api/session/", (route) =>
            route.fulfill({
                json: { ...sessionIdentity(account.current), language },
            }),
        );
        await page.goto(`${plantPath}/settings/?view=reminders`);
        await expect(page.getByText(words.planFiler)).toBeVisible();
    });

    for (const [updates, offered] of [
        ["plan", 0],
        ["day", 1],
    ] as const)
        test(`a plant that files no plan keeps the answer ${updates} and is offered the day ${offered} times in ${language}`, async ({
            page,
        }) => {
            const { account } = await reminderApi(page, {
                enabled: true,
                updates,
                filesPlan: false,
            });
            await page.route("**/api/session/", (route) =>
                route.fulfill({
                    json: { ...sessionIdentity(account.current), language },
                }),
            );
            await page.goto(`${plantPath}/settings/?view=reminders`);
            await expect(
                page.getByRole("radio", { name: words.untilTime }),
            ).toBeVisible();
            await expect(
                page.getByRole("radio", { name: words.allDay }),
            ).toHaveCount(offered);
        });

    test(`a time that has passed says that today's email leaves on saving in ${language}`, async ({
        page,
    }) => {
        await page.clock.setFixedTime(at("11:00"));
        const { account } = await reminderApi(page, {
            enabled: true,
            sendTime: "14:00",
            nextSendAt: at("14:00"),
            filesPlan: false,
        });
        await page.route("**/api/session/", (route) =>
            route.fulfill({
                json: { ...sessionIdentity(account.current), language },
            }),
        );
        await page.goto(`${plantPath}/settings/?view=reminders`);
        await expect(
            page.getByRole("radio", { name: words.untilTime }),
        ).toBeChecked();
        await expect(page.getByText(words.deadlines)).toHaveCount(0);
        const time = page.getByLabel(words.time, { exact: true });
        await time.selectOption("10:00");
        await expect(time).toHaveAccessibleDescription(words.now);
        await time.selectOption("12:00");
        await expect(time).toHaveAccessibleDescription("");
    });

    for (const [sendTime, updates] of [
        ["14:00", "none"],
        ["15:30", "plan"],
        ["20:00", "day"],
    ] as const)
        test(`a member reads an email at ${sendTime} with the answer ${updates} as daily alone in ${language}`, async ({
            page,
        }) => {
            const { account } = await reminderApi(page, {
                enabled: true,
                sendTime,
                updates,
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
            await page.goto(`${plantPath}/settings/?view=reminders`);
            await expect(
                page.getByText(words.lineAlone(sendTime), { exact: true }),
            ).toBeVisible();
        });

    test(`a member reads the enabled email schedule as text in ${language}`, async ({
        page,
    }) => {
        const { account } = await reminderApi(page, {
            enabled: true,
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
            words.line,
            words.language,
            "English",
            words.recipients,
            words.count,
        ]) {
            await expect(panel.getByText(value, { exact: true })).toBeVisible();
        }
        await expect(panel.locator("input, select, button")).toHaveCount(0);
        await noOverflow(page);
        await page.setViewportSize({ width: 320, height: 844 });
        await noOverflow(page);
        expect(await accessibilityViolations(page)).toEqual([]);
    });
}

for (const [state, unsaved] of [
    ["never saved", true],
    ["saved off", false],
] as const) {
    test(`a member sees no settings summary with email ${state}`, async ({
        page,
    }) => {
        await reminderApi(page, {
            unsaved,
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
            unsaved ? [] : [/^Last email: .+ · Sent$/],
        );
        await expect(
            email.getByRole("heading", { name: labels.en.email, exact: true }),
        ).toBeVisible();
        await expect(email.getByText("Off", { exact: true })).toBeVisible();
        await expect(
            page.locator("summary", { hasText: /^Forecast email history$/ }),
        ).toBeVisible();
        for (const label of [
            labels.en.line,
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

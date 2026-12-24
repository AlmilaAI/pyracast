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
        line: "Every day around 09:30, at the latest 10:00; again if the forecast changes.",
        email: "Forecast email",
        views: ["Forecast email", "Technical details", "Licence and sales"],
        enabled: "Send forecast email for this plant",
        language: "Email language",
        recipients: "Recipients",
        count: "2 recipients",
        on: "On",
    },
    tr: {
        line: "Her gün 09:30 civarında, en geç 10:00'da; tahmin değişirse yeniden.",
        email: "Tahmin e-postası",
        views: ["Tahmin e-postası", "Teknik bilgiler", "Lisans ve satış"],
        enabled: "Bu santral için tahmin e-postası gönder",
        language: "E-posta dili",
        recipients: "Alıcılar",
        count: "2 alıcı",
        on: "Açık",
    },
};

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

    test(`an administrator reads when the email goes and sets no time in ${language}`, async ({
        page,
    }) => {
        const { account } = await reminderApi(page);
        await page.route("**/api/session/", (route) =>
            route.fulfill({
                json: { ...sessionIdentity(account.current), language },
            }),
        );
        await page.setViewportSize({ width: 320, height: 844 });
        await page.goto(`${plantPath}/settings/?view=reminders`);
        await expect(
            page.getByLabel(words.enabled),
        ).toHaveAccessibleDescription(words.line);
        await expect(page.getByText(words.line, { exact: true })).toBeVisible();
        await expect(page.locator("input[type=time]")).toHaveCount(0);
        await noOverflow(page);
        expect(await accessibilityViolations(page)).toEqual([]);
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

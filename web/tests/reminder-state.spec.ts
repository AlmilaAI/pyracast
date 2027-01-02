import { expect, test } from "./support/test";
import type { Page } from "@playwright/test";
import schema from "../openapi.json";
import type { components } from "../src/lib/schema";
import {
    accountWith,
    mockApi,
    paged,
    plant,
    region,
    sessionIdentity,
    tenantRow,
    user,
} from "./support/workspace";

const STATES = [
    ["sending", "On", "Forecast email: Not sent", "approved"],
    [
        "forecasts_off",
        "Forecasts off",
        "Forecast email: Forecasts off",
        "approved",
    ],
    ["paused_by_user", "Off", null, "approved"],
    [
        "waiting_for_approval",
        "Waiting for approval by Pyracast",
        null,
        "pending",
    ],
    [
        "no_recipients",
        "No recipients",
        "Forecast email: No recipients",
        "approved",
    ],
    [
        "invalid_recipient",
        "Invalid address",
        "Forecast email: Invalid address",
        "approved",
    ],
    [
        "over_recipient_limit",
        "Too many recipients",
        "Forecast email: Too many recipients",
        "approved",
    ],
] as const;

const LAST = {
    is_update: false,
    scheduled_for: "2026-01-01T05:00:00Z",
    status: "failed",
    last_error: "mail_rejected",
} as const;

type Delivery = components["schemas"]["ReminderDeliveryOutput"];
type FirstEmail = components["schemas"]["FirstEmailWaitOutput"];
type Reason = FirstEmail["reasons"][number];

async function plantList(
    page: Page,
    reminder: unknown,
    status: string = region.status,
) {
    await page.route("**/api/tenants/1/sites/", (route) =>
        route.fulfill({
            json: paged([{ ...region, status, plant, reminder }]),
        }),
    );
}

async function openEmail(page: Page) {
    await page.goto("/app/");
    await page.getByRole("link", { name: /East array/ }).click();
    await page.getByRole("button", { name: "Settings", exact: true }).click();
    await page
        .getByRole("button", { name: "Forecast email", exact: true })
        .click();
    return page.getByRole("region", { name: "Forecast email" });
}

async function reminders(
    page: Page,
    state: string,
    administrator = true,
    deliveries: Delivery[] = [
        {
            id: 1,
            ...LAST,
            recipient_count: 1,
            recipients: [user.email],
            recipient_roles: null,
            returned: null,
            collected_at: null,
            source_age_seconds: null,
            sent_at: null,
            late: null,
            forecast_status: null,
            forecast_complete: null,
        },
    ],
    firstEmail: FirstEmail | null = null,
    nextSendAt: string | null = null,
    awaitsFirstApproval = false,
    firstEmailTo: "creator" | "administrator" | null = "creator",
) {
    await page.route("**/reminders/", (route) =>
        route.fulfill({
            json: {
                enabled: state !== "paused_by_user",
                state,
                revision: 3,
                language: "en",
                include_workspace_members: false,
                hide_recipients: true,
                addresses: administrator
                    ? {
                          recipients: [user.email],
                          workspace_recipients: [],
                          members: [],
                          added: [
                              {
                                  address: user.email,
                                  role: null,
                                  eligible: true,
                                  memberships: [],
                              },
                          ],
                      }
                    : null,
                recipient_limit: 5,
                recipient_count: 1,
                workspace_member_count: 0,
                recipient_limit_exceeded: false,
                send_time: "09:00",
                updates: "plan",
                next_send_at: nextSendAt,
                forecasts_off_since:
                    state === "forecasts_off" ? "2025-02-04" : null,
                files_plan: true,
                deliveries,
                first_email: firstEmail,
                awaits_first_approval: awaitsFirstApproval,
                first_email_to: awaitsFirstApproval ? firstEmailTo : null,
            },
        }),
    );
}

for (const role of ["admin", "viewer"] as const) {
    for (const language of ["en", "tr"] as const) {
        test(`history explains a saved forecast once and shows only the outcome for a current forecast (${role}, ${language})`, async ({
            page,
        }) => {
            await page.setViewportSize({ width: 390, height: 844 });
            const account = await mockApi(page);
            account.current = accountWith({ language_preference: language });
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
            await plantList(page, null);
            const saved: Delivery = {
                id: 1,
                is_update: false,
                scheduled_for: "2026-01-01T05:00:00Z",
                status: "sent",
                last_error: "",
                recipient_count: 1,
                recipients: role === "admin" ? [user.email] : null,
                recipient_roles: null,
                returned: null,
                collected_at: "2026-01-01T04:50:00Z",
                source_age_seconds: 600,
                sent_at: "2026-01-01T05:00:00Z",
                late: false,
                forecast_status: "saved_complete",
                forecast_complete: true,
            };
            await reminders(page, "sending", role === "admin", [
                saved,
                {
                    ...saved,
                    id: 2,
                    is_update: true,
                    forecast_status: "current",
                },
            ]);
            await page.goto(
                `/app/w/1/plants/${region.id}/settings/?view=reminders`,
            );
            const history =
                language === "en"
                    ? "Forecast email history"
                    : "Tahmin e-postası geçmişi";
            const historyPanel = page.locator("details.panel", {
                has: page.locator("summary", { hasText: history }),
            });
            await historyPanel.locator("> summary").click();
            const items = historyPanel.locator("ul > li");
            const savedRow = items.nth(0);
            const currentRow = items.nth(1);
            const sentence =
                language === "en"
                    ? "Prepared with the previous forecast."
                    : "Önceki tahminle hazırlandı.";

            await expect(
                savedRow.getByText(sentence, { exact: true }),
            ).toHaveCount(1);
            await expect(savedRow.locator("details > summary")).toContainText(
                language === "en" ? "1 Jan 2026, 08:00" : "1 Ocak 2026, 08:00",
            );
            await expect(savedRow.locator("details > summary")).toContainText(
                language === "en" ? "Sent" : "Gönderildi",
            );
            await expect(savedRow).not.toContainText("07:50");
            const update = language === "en" ? "Update" : "Güncelleme";
            await expect(savedRow).not.toContainText(update);
            await expect(currentRow).toContainText(update);
            await expect(currentRow.locator("details > summary")).toContainText(
                language === "en" ? "Sent" : "Gönderildi",
            );
            await expect(currentRow).not.toContainText(sentence);
        });
    }
}

for (const state of schema.components.schemas.ReminderStateEnum.enum) {
    for (const role of ["admin", "viewer"] as const) {
        for (const language of ["en", "tr"] as const) {
            test(`the ${state} email settings show plant information at phone width (${role}, ${language})`, async ({
                page,
            }) => {
                await page.setViewportSize({ width: 390, height: 844 });
                const account = await mockApi(page);
                account.current = accountWith({
                    language_preference: language,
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
                await plantList(
                    page,
                    { state, last_delivery: LAST },
                    state === "waiting_for_approval" ? "pending" : "approved",
                );
                await reminders(page, state, role === "admin");
                await page.goto(
                    `/app/w/1/plants/${region.id}/settings/?view=reminders`,
                );
                const panel = page.getByRole("region", {
                    name:
                        language === "en"
                            ? "Forecast email"
                            : "Tahmin e-postası",
                });

                await expect(
                    panel.getByRole("status").filter({
                        hasText: /The email was rejected|E-posta reddedildi/,
                    }),
                ).toBeVisible();
                await expect(
                    panel.getByText(
                        language === "en"
                            ? "Forecast emails have been off since Tuesday 4 February 2025. To turn them on again, write to info@pyracast.app."
                            : "Tahmin e-postaları 4 Şubat 2025 Salı gününden beri kapalı. Yeniden açmak için info@pyracast.app adresine yazın.",
                    ),
                ).toHaveCount(state === "forecasts_off" ? 1 : 0);
                if (role === "viewer")
                    await expect(
                        panel.getByText(
                            /^(At your chosen time,|Seçtiğiniz saat) 09:00/,
                        ),
                    ).toHaveCount(
                        state === "forecasts_off" || state === "paused_by_user"
                            ? 0
                            : 1,
                    );
                await expect(
                    panel.getByText(
                        /Forecast email paused|Tahmin e-postası duraklatıldı/i,
                    ),
                ).toHaveCount(0);
                await expect(
                    panel.getByText(/Write to Pyracast|Pyracast'e yazın/i),
                ).toHaveCount(0);
            });
        }
    }
}

for (const [state, label, line, status] of STATES) {
    test(`the plant list and the reminders screen name the ${state} state with the latest outcome`, async ({
        page,
    }) => {
        await mockApi(page);
        await plantList(page, { state, last_delivery: LAST }, status);
        await reminders(page, state);
        await page.goto("/app/");
        const card = page.getByRole("link", { name: /East array/ });
        await expect(card.locator(".plant-row-problem")).toHaveText(
            line ? [line] : [],
        );
        await card.click();
        await expect(page.getByLabel("Day", { exact: true })).toBeVisible();
        await page
            .getByRole("button", { name: "Settings", exact: true })
            .click();
        await page
            .getByRole("button", { name: "Forecast email", exact: true })
            .click();
        const panel = page.getByRole("region", { name: "Forecast email" });
        await expect(panel.getByText(label, { exact: true })).toHaveCount(
            state === "sending" ? 0 : 1,
        );
        const last = panel.getByRole("status").filter({
            hasText: "Last email",
        });
        await expect(last).toContainText(/^Last email: .+ · Not sent\. /);
        await expect(last).toContainText("The email was rejected.");
    });
}

for (const [last_error, status, shown] of [
    [
        "provisional_forecast",
        "skipped",
        "The forecast emails start once there are 14 days of production.",
    ],
    [
        "cancelled_by_settings_change",
        "cancelled",
        /^Last email: .+ · Cancelled\. Cancelled because the forecast email settings changed\.$/,
    ],
] as const)
    test(`the forecast email form says why the last email was ${status}: ${last_error}`, async ({
        page,
    }) => {
        await mockApi(page);
        await plantList(page, {
            state: "sending",
            last_delivery: { ...LAST, status, last_error },
        });
        await reminders(page, "sending", true, [
            {
                id: 1,
                is_update: false,
                scheduled_for: LAST.scheduled_for,
                status,
                last_error,
                recipient_count: 1,
                recipients: [user.email],
                recipient_roles: null,
                returned: null,
                collected_at: null,
                source_age_seconds: null,
                sent_at: null,
                late: null,
                forecast_status: null,
                forecast_complete: null,
            },
        ]);
        await expect((await openEmail(page)).getByRole("status")).toHaveText(
            shown,
        );
    });

const reason = (
    code: Reason["code"],
    remedy: Reason["remedy"] = null,
    actor: Reason["actor"] = "workspace_admin",
): Reason => ({
    code,
    remedy,
    actor,
    first_day: null,
    missing_field: null,
    mount_kind: null,
    other_description: null,
    storage_present: null,
    other_generation_present: null,
    after_approval: null,
    progress: null,
});
const settings = `/app/w/1/plants/${region.id}/settings/`;

for (const { wait, startsOn, line, sentence, readonly, link, href } of [
    {
        wait: "a code to confirm",
        startsOn: null,
        line: reason("no_production_data", "market_code_connect"),
        sentence: { en: "EIC code found.", tr: "EIC kodu bulundu." },
        readonly: {
            en: "EIC code found. The workspace administrator needs to confirm it.",
            tr: "EIC kodu bulundu. Çalışma alanı yöneticisinin kodu onaylaması gerekiyor.",
        },
        link: { en: "Confirm EIC code", tr: "EIC kodunu onayla" },
        href: `${settings}?view=configuration#plant-code`,
    },
    {
        wait: "a power to correct",
        startsOn: null,
        line: reason("production_above_power"),
        sentence: {
            en: "Production is higher than the plant's details allow. Check the panel power (DC), panel direction, meter point and the unit of the production values.",
            tr: "Üretim, santral bilgilerine göre fazla yüksek. Panel gücünü (DC), panel yönünü, ölçüm noktasını ve üretim değerlerinin birimini kontrol edin.",
        },
        readonly: {
            en: "Production is higher than the plant's details allow. The workspace administrator needs to check the panel power (DC), panel direction, meter point and the unit of the production values.",
            tr: "Üretim, santral bilgilerine göre fazla yüksek. Çalışma alanı yöneticisinin panel gücünü (DC), panel yönünü, ölçüm noktasını ve üretim değerlerinin birimini kontrol etmesi gerekiyor.",
        },
        link: { en: "Open technical details", tr: "Teknik bilgileri aç" },
        href: `${settings}?view=configuration`,
    },
    {
        wait: "a longer file",
        startsOn: null,
        line: reason("gathering_history", "production_file"),
        sentence: {
            en: "Upload hourly production for at least the last 14 days (ideally 3 weeks).",
            tr: "En az son 14 günün saatlik üretimini yükleyin (önerimiz 3 hafta).",
        },
        readonly: {
            en: "The workspace administrator needs to upload hourly production for at least the last 14 days (ideally 3 weeks).",
            tr: "Çalışma alanı yöneticisinin en az son 14 günün saatlik üretimini yüklemesi gerekiyor (önerimiz 3 hafta).",
        },
        link: { en: "Upload production file", tr: "Üretim dosyası yükle" },
        href: `/app/w/1/plants/${region.id}/production/#production-import`,
    },
    {
        wait: "days of production",
        startsOn: "2027-01-04",
        line: reason("gathering_history", null, "none"),
        sentence: {
            en: "Forecasting starts once 7 days of output are available.",
            tr: "7 günlük üretim verisi gelince tahmin hazırlanır.",
        },
        readonly: {
            en: "Forecasting starts once 7 days of output are available.",
            tr: "7 günlük üretim verisi gelince tahmin hazırlanır.",
        },
        link: null,
        href: null,
    },
] as const)
    for (const role of ["admin", "viewer"] as const)
        for (const language of ["en", "tr"] as const)
            test(`the settings say that the first forecast email waits for ${wait} (${role}, ${language})`, async ({
                page,
            }) => {
                await page.setViewportSize({ width: 390, height: 844 });
                const account = await mockApi(page);
                account.current = accountWith({
                    language_preference: language,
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
                await plantList(page, {
                    state: "sending",
                    last_delivery: null,
                });
                await reminders(
                    page,
                    "sending",
                    role === "admin",
                    [],
                    { reasons: [line], starts_on: startsOn },
                    "2027-01-01T06:00:00Z",
                );
                await page.goto(`${settings}?view=reminders`);

                const panel = page.getByRole("region", {
                    name:
                        language === "en"
                            ? "Forecast email"
                            : "Tahmin e-postası",
                });
                await expect(panel.getByRole("status")).toHaveText(
                    startsOn
                        ? [
                              {
                                  en: "Forecast emails start on 4 Jan 2027 at the earliest.",
                                  tr: "Tahmin e-postaları en erken 4 Ocak 2027 günü başlar.",
                              }[language],
                          ]
                        : [],
                );
                await expect(
                    panel.getByText(
                        (role === "admin" ? sentence : readonly)[language],
                        { exact: true },
                    ),
                ).toBeVisible();
                await expect(
                    panel.getByText(/Next email:|Sıradaki e-posta:/),
                ).toHaveCount(0);
                const links = panel.getByRole("link");
                if (link && role === "admin") {
                    await expect(links).toHaveText(link[language]);
                    await expect(links).toHaveAttribute("href", href);
                } else await expect(links).toHaveCount(0);
            });

test("the settings say that the first forecast email waits for 14 days of production", async ({
    page,
}) => {
    await mockApi(page);
    await plantList(page, { state: "sending", last_delivery: null });
    await reminders(page, "sending", true, [], {
        reasons: [],
        starts_on: null,
    });
    await expect((await openEmail(page)).getByRole("status")).toHaveText(
        "The forecast emails start once there are 14 days of production.",
    );
});

test("a plant whose forecast email was never saved shows no forecast email line", async ({
    page,
}) => {
    await mockApi(page);
    await plantList(page, null);
    await page.goto("/app/");
    const card = page.getByRole("link", { name: /East array/ });
    await expect(card).toBeVisible();
    await expect(card).not.toContainText("Forecast email");
});

for (const [status, outcome] of [
    ["sent", "was last sent"],
    [null, "has not been sent yet"],
] as const)
    test(`a plant whose forecast email is on and ${outcome} shows no forecast email line`, async ({
        page,
    }) => {
        await mockApi(page);
        await plantList(page, {
            state: "sending",
            last_delivery: status && { ...LAST, status, last_error: "" },
        });
        await page.goto("/app/");
        const card = page.getByRole("link", { name: /East array/ });
        await expect(card).toHaveText(
            /^East array 5\sMWp\s+No forecast for tomorrow\.\s*$/,
        );
    });

test("a plant whose forecast email is on and not known to have been sent says so", async ({
    page,
}) => {
    await mockApi(page);
    await plantList(page, {
        state: "sending",
        last_delivery: { ...LAST, status: "uncertain", last_error: "" },
    });
    await page.goto("/app/");
    const card = page.getByRole("link", { name: /East array/ });
    await expect(card).toContainText("Forecast email: Not known whether sent");
});

for (const [status, lastError] of [
    ["skipped", "missed_schedule"],
    ["cancelled", "cancelled_by_settings_change"],
] as const)
    test(`a plant whose forecast email is on and whose last email was ${status} says it was not sent`, async ({
        page,
    }) => {
        await mockApi(page);
        await plantList(page, {
            state: "sending",
            last_delivery: { ...LAST, status, last_error: lastError },
        });
        await page.goto("/app/");
        const card = page.getByRole("link", { name: /East array/ });
        await expect(card.locator(".plant-row-problem")).toHaveText(
            "Forecast email: Not sent",
        );
    });

for (const [status, attention, tag, reason] of [
    ["rejected", "review_rejected", "Not approved", null],
    [
        "suspended",
        "suspended",
        "Suspended",
        "Forecasts for this plant are stopped. Write to Pyracast: info@pyracast.app",
    ],
] as const)
    test(`a ${status} plant whose forecast email waits shows only the plant's own state`, async ({
        page,
    }) => {
        await mockApi(page);
        await page.route("**/api/tenants/1/sites/", (route) =>
            route.fulfill({
                json: paged([
                    {
                        ...region,
                        status,
                        attention,
                        plant,
                        reminder: {
                            state: "waiting_for_approval",
                            last_delivery: LAST,
                        },
                    },
                ]),
            }),
        );
        await page.goto("/app/");
        const card = page.getByRole("link", { name: /East array/ });
        await expect(card.locator(".tag")).toHaveText(tag);
        await expect(card.locator(".plant-row-problem")).toHaveText(
            reason ? [reason] : [],
        );
    });

test("a member sees the pending approval status without email settings controls", async ({
    page,
}) => {
    await mockApi(page);
    await page.route("**/api/tenants/", (route) =>
        route.fulfill({
            json: paged([
                tenantRow({ id: 1, name: "Sunfield Energy", role: "viewer" }),
            ]),
        }),
    );
    await plantList(
        page,
        { state: "waiting_for_approval", last_delivery: LAST },
        "pending",
    );
    await reminders(page, "waiting_for_approval");
    const panel = await openEmail(page);
    await expect(
        panel.getByText("Waiting for approval by Pyracast", { exact: true }),
    ).toBeVisible();
    await expect(panel.locator("input, select, button")).toHaveCount(0);
});

const RESTORED = {
    en: {
        history: "Forecast email history",
        reason: "Delivery could not be confirmed after recovery",
        recipients: "Recipients not known",
    },
    tr: {
        history: "Tahmin e-postası geçmişi",
        reason: "Kurtarma sonrasında e-postanın ulaşıp ulaşmadığı doğrulanamadı",
        recipients: "Alıcılar bilinmiyor",
    },
} as const;

for (const role of ["admin", "viewer"] as const) {
    for (const language of ["en", "tr"] as const) {
        test(`history says a slot recorded after a recovery may have gone out to unknown recipients (${role}, ${language})`, async ({
            page,
        }) => {
            await page.setViewportSize({ width: 390, height: 844 });
            const account = await mockApi(page);
            account.current = accountWith({ language_preference: language });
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
            await plantList(page, null);
            await reminders(page, "sending", role === "admin", [
                {
                    id: 1,
                    is_update: false,
                    scheduled_for: "2026-01-01T05:00:00Z",
                    status: "skipped",
                    last_error: "restored",
                    recipient_count: null,
                    recipients: null,
                    recipient_roles: null,
                    returned: null,
                    collected_at: null,
                    source_age_seconds: null,
                    sent_at: null,
                    late: null,
                    forecast_status: null,
                    forecast_complete: null,
                },
            ]);
            await page.goto(
                `/app/w/1/plants/${region.id}/settings/?view=reminders`,
            );
            const text = RESTORED[language];
            const historyPanel = page.locator("details.panel", {
                has: page.locator("summary", { hasText: text.history }),
            });
            await historyPanel.locator("> summary").click();
            const row = historyPanel.locator("ul > li").nth(0);
            await expect(row).toContainText(text.reason);
            await row.locator("details > summary").click();
            await expect(row).toContainText(text.recipients);
            await expect(row).not.toContainText(user.email);
        });
    }
}

test("a plant whose last forecast email was recorded after a recovery says it is not known whether it was sent", async ({
    page,
}) => {
    await mockApi(page);
    await plantList(page, {
        state: "sending",
        last_delivery: { ...LAST, status: "skipped", last_error: "restored" },
    });
    await page.goto("/app/");
    const card = page.getByRole("link", { name: /East array/ });
    await expect(card.locator(".plant-row-problem")).toHaveText(
        "Forecast email: Not known whether sent",
    );
});

for (const role of ["admin", "viewer"] as const) {
    for (const language of ["en", "tr"] as const) {
        test(`a never-approved plant shows only the approval notice at 390 px (${role}, ${language})`, async ({
            page,
        }) => {
            await page.setViewportSize({ width: 390, height: 844 });
            const account = await mockApi(page);
            account.current = accountWith({ language_preference: language });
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
            await plantList(page, null, "pending");
            await reminders(
                page,
                "paused_by_user",
                role === "admin",
                undefined,
                null,
                null,
                true,
            );
            await page.goto(
                `/app/w/1/plants/${region.id}/settings/?view=reminders`,
            );
            const heading =
                language === "en" ? "Forecast email" : "Tahmin e-postası";
            const section = page.getByRole("region", { name: heading });
            const starts =
                language === "en"
                    ? "Once the plant is approved, the forecast email starts going to the person who added it."
                    : "Santral onaylanınca tahmin e-postası, santrali ekleyen kişiye gitmeye başlar.";
            const change =
                language === "en"
                    ? "You can then change who receives it, or switch it off, here."
                    : "O zaman buradan alıcıları değiştirebilir veya e-postayı kapatabilirsiniz.";
            await expect(section.locator("p")).toHaveText(
                role === "admin" ? `${starts} ${change}` : starts,
            );
            await expect(section.locator(".tag")).toHaveCount(0);
            await expect(section.locator("form")).toHaveCount(0);
            await expect(section.getByRole("status")).toHaveCount(0);
            await expect(page.locator("details.panel")).toHaveCount(0);
            expect(
                await page.evaluate(() => document.documentElement.scrollWidth),
            ).toBeLessThanOrEqual(390);
        });
    }
}

for (const [to, sentence] of [
    [
        "administrator",
        "Once the plant is approved, the forecast email starts going to the workspace administrator. You can then change who receives it, or switch it off, here.",
    ],
    [
        null,
        "Once the plant is approved, the recipients of the forecast email can be chosen here.",
    ],
] as const) {
    test(`before the first approval the screen says who the email starts for (${to ?? "nobody"})`, async ({
        page,
    }) => {
        await mockApi(page);
        await plantList(page, null, "pending");
        await reminders(
            page,
            "paused_by_user",
            true,
            undefined,
            null,
            null,
            true,
            to,
        );
        await page.goto(
            `/app/w/1/plants/${region.id}/settings/?view=reminders`,
        );
        await expect(
            page.getByRole("region", { name: "Forecast email" }).locator("p"),
        ).toHaveText(sentence);
    });
}

test("a plant waiting for re-approval keeps its forecast email form at 390 px", async ({
    page,
}) => {
    await page.setViewportSize({ width: 390, height: 844 });
    await mockApi(page);
    await plantList(page, null, "pending");
    await reminders(page, "waiting_for_approval", true, [], null, null, false);
    await page.goto(`/app/w/1/plants/${region.id}/settings/?view=reminders`);
    const section = page.getByRole("region", { name: "Forecast email" });
    await expect(
        section.getByText("Waiting for approval by Pyracast", { exact: true }),
    ).toBeVisible();
    await expect(
        section.getByText(
            "The forecast email can be turned on after Pyracast approves this plant.",
            { exact: true },
        ),
    ).toBeVisible();
    await expect(
        section.getByRole("button", { name: "Save", exact: true }),
    ).toBeVisible();
    await expect(
        section.getByText(
            "Once the plant is approved, the forecast email starts going to the person who added it.",
        ),
    ).toHaveCount(0);
    expect(
        await page.evaluate(() => document.documentElement.scrollWidth),
    ).toBeLessThanOrEqual(390);
});

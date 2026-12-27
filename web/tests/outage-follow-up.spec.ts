import type { Page } from "@playwright/test";
import type { components } from "@/lib/schema";
import { plantPath } from "./support/forecast-series";
import { activeOutage } from "./support/plant-screens";
import { expect, test } from "./support/test";
import {
    accountWith,
    answer,
    mockApi,
    paged,
    plant,
    region,
    sessionIdentity,
    tenantRow,
} from "./support/workspace";

type Schemas = components["schemas"];
type FollowUp = Schemas["ChangeFollowUpOutput"];

const day = "2026-11-12";
const nobodyWrites: FollowUp = {
    email: "none",
    leaves_at: null,
    files_plan: true,
    all_day_reaches: false,
    misses_open_hours: false,
};

async function openOutages(
    page: Page,
    {
        role = "admin",
        language = "tr",
        rows = [],
    }: {
        role?: "admin" | "viewer";
        language?: "en" | "tr";
        rows?: Schemas["IncidentListOutput"][];
    } = {},
) {
    await page.setViewportSize({ width: 390, height: 844 });
    await page.clock.setFixedTime(new Date("2026-11-11T13:00:00Z"));
    const account = await mockApi(page);
    account.current = accountWith({ language_preference: language });
    await page.route("**/api/session/", (route) =>
        route.fulfill({
            json: { ...sessionIdentity(account.current), language },
        }),
    );
    await page.route("**/api/tenants/", (route) =>
        route.fulfill({
            json: paged([tenantRow({ id: 1, name: "Sunfield Energy", role })]),
        }),
    );
    await page.route("**/api/**/plants/*/outages/", (route) =>
        route.request().method() === "GET"
            ? route.fulfill({
                  json: answer("IncidentPage", {
                      ...paged(rows),
                      can_propose: role === "viewer",
                      proposal_unavailable_reason:
                          role === "admin" ? "admin_edits_directly" : null,
                  }),
              })
            : route.fallback(),
    );
}

async function reportFullOutage(page: Page, language: "en" | "tr") {
    const tr = language === "tr";
    await page.goto(`${plantPath}/outages/`);
    await page
        .getByRole("button", {
            name: tr ? "Kesinti bildir" : "Report outage",
            exact: true,
        })
        .click();
    await page
        .locator("form select[name=effect]")
        .selectOption("plant_stopped");
    await page.locator('form [name="stands_tomorrow"][value="yes"]').check();
    await page.locator("form select[name=kind]").selectOption("grid");
    await page.locator("form button[type=submit]").click();
}

for (const { name, language, update, followUp, lines, link } of [
    {
        name: "a large change is mailed by the end of the open window",
        language: "tr",
        update: true,
        followUp: {
            ...nobodyWrites,
            email: "update",
            leaves_at: "15:25",
        },
        lines: [
            "Yarının tahmini bu kesinti yüzünden 0 MWh. Tahmini göster",
            "12 Kasım 2026 tahmini güncelleniyor.",
            "Tahmin yeterince değişirse en geç 15:25'te yeni e-posta gider.",
        ],
        link: false,
    },
    {
        name: "a full outage after the last window sends its reporter to who files the plan",
        language: "tr",
        update: false,
        followUp: { ...nobodyWrites, all_day_reaches: true },
        lines: [
            "Yarının tahmini bu kesinti yüzünden 0 MWh. Tahmini göster",
            "Bugün bunun için e-posta beklemeyin; planı giren kişiye siz haber verin. 20:00'ye kadar tekrar gönderimi aç",
        ],
        link: true,
    },
    {
        name: "a plant without a plan hears nothing of one",
        language: "en",
        update: false,
        followUp: { ...nobodyWrites, files_plan: false },
        lines: [
            "Tomorrow's forecast is 0 MWh because of this outage. View forecast",
            "Do not count on an email about this today; tell whoever uses the forecast.",
        ],
        link: false,
    },
    {
        name: "before the daily email the change is part of it",
        language: "en",
        update: false,
        followUp: { ...nobodyWrites, email: "regular", leaves_at: "09:00" },
        lines: [
            "Tomorrow's forecast is 0 MWh because of this outage. View forecast",
            "Today's email (09:00) will carry the change.",
        ],
        link: false,
    },
    {
        name: "the daily email comes too late for some of today's hours",
        language: "tr",
        update: false,
        followUp: {
            ...nobodyWrites,
            email: "regular",
            leaves_at: "09:00",
            misses_open_hours: true,
        },
        lines: [
            "Yarının tahmini bu kesinti yüzünden 0 MWh. Tahmini göster",
            "Değişiklik bugünkü e-postada olacak (09:00). Bugünün saatleri için planı giren kişiye hemen siz haber verin.",
        ],
        link: false,
    },
] as const) {
    test(`the receipt of an outage: ${name}`, async ({ page }) => {
        await openOutages(page, { language });
        await page.route("**/api/**/plants/*/outages/", (route) =>
            route.request().method() === "POST"
                ? route.fulfill({
                      status: 201,
                      json: {
                          ...activeOutage,
                          forecast_update: update
                              ? {
                                    changed_days: 1,
                                    first_date: day,
                                    last_date: day,
                                }
                              : null,
                          change_follow_up: followUp,
                          tomorrow_forecast: "zero",
                      },
                  })
                : route.fallback(),
        );

        await reportFullOutage(page, language);

        const receipt = page.locator("[data-screen-status] .notice");
        await expect(receipt.locator("p")).toHaveText([...lines]);
        const settings = receipt.locator(`a[href="${plantPath}/settings/"]`);
        await expect(settings).toHaveCount(link ? 1 : 0);
    });
}

test("a member reads that a proposed outage leaves the forecast unchanged", async ({
    page,
}) => {
    await openOutages(page, { role: "viewer" });
    await page.route("**/change-requests/incidents/", (route) =>
        route.fulfill({
            status: 201,
            json: answer("ChangeRequestSummaryOutput", {
                id: 99,
                kind: "incident",
                status: "pending",
            }),
        }),
    );

    await reportFullOutage(page, "tr");

    await expect(page.locator("[data-screen-status] .notice")).toHaveText(
        "Onaya gönderildi. Yönetici onaylayana kadar tahmin değişmez.",
    );
});

test("an open outage names who recorded it and when it was last confirmed", async ({
    page,
}) => {
    const loss = {
        ...activeOutage,
        open_loss_recorded_by: "Ayşe Kaya",
    };
    await openOutages(page, {
        rows: [
            {
                ...loss,
                id: 52,
                title: "Fider",
                open_loss_confirmed_on: "2026-11-10",
            },
            loss,
            { ...activeOutage, id: 53, title: "Bitti", status: "resolved" },
        ],
    });

    await page.goto(`${plantPath}/outages/`);

    const line = (title: string) =>
        page.locator("article", { hasText: title }).getByText("Kaydeden");
    await expect(line("Fider")).toHaveText(
        "Kaydeden: Ayşe Kaya, 9 Kasım 2026 · Son teyit: 10 Kasım 2026",
    );
    await expect(line(activeOutage.title)).toHaveText(
        "Kaydeden: Ayşe Kaya, 9 Kasım 2026",
    );
    await expect(line("Bitti")).toHaveCount(0);
});

test("some stations back from tomorrow: the page says what follows and keeps who recorded the rest", async ({
    page,
}) => {
    const loss: Schemas["IncidentListOutput"] = {
        ...activeOutage,
        effect: "stations_out",
        stations_out: [3, 4, 9],
        open_loss_recorded_by: "Ayşe Kaya",
        open_loss_confirmed_on: "2026-11-10",
    };
    const rows = [loss];
    await openOutages(page, { rows });
    await page.route("**/outages/51/resolve/", (route) => {
        const rest = { ...loss, revision: 2, stations_out: [4, 9] };
        rows[0] = { ...rest, open_loss_confirmed_on: "2026-11-11" };
        return route.fulfill({
            json: answer("IncidentOutput", {
                ...rest,
                forecast_update: {
                    changed_days: 1,
                    first_date: day,
                    last_date: day,
                },
                change_follow_up: { ...nobodyWrites, all_day_reaches: true },
            }),
        });
    });
    await page.goto(`${plantPath}/outages/`);
    const card = page.locator("article", { hasText: loss.title });

    await card.getByRole("button", { name: "Yeniden devrede" }).click();
    for (const number of [4, 9])
        await card
            .getByRole("checkbox", { name: `İstasyon ${number}`, exact: true })
            .uncheck();
    await card.getByRole("radio", { name: "Yarın", exact: true }).check();
    await card.getByRole("button", { name: "Kaydet", exact: true }).click();

    await expect(page.getByRole("main").locator(".notice p")).toHaveText([
        "12 Kasım 2026 tahmini güncelleniyor. Tahmini göster",
        "Bugün bunun için e-posta beklemeyin; planı giren kişiye siz haber verin. 20:00'ye kadar tekrar gönderimi aç",
    ]);
    await expect(card.getByText("Kaydeden")).toHaveText(
        "Kaydeden: Ayşe Kaya, 9 Kasım 2026 · Son teyit: 11 Kasım 2026",
    );
});

test("an approval in the inbox says what follows for that plant", async ({
    page,
}) => {
    await openOutages(page);
    const summary = {
        id: 41,
        kind: "incident",
        status: "pending",
        plant_id: plant.id,
        plant_name: plant.name,
        region_id: region.id,
        timezone: region.timezone,
        incident_action: "cancel",
        incident_title: "Fider",
        period_start: "2026-11-11T08:00:00Z",
        period_end: null,
        item_count: 1,
        created_at: "2026-11-11T10:00:00Z",
        proposed_by: { name: "Ayşe Kaya" },
        former_member: false,
        unread: true,
        can_review: true,
    } as const;
    await page.route("**/api/**/change-requests/**", (route) => {
        const path = new URL(route.request().url()).pathname;
        if (path.endsWith("/approve/"))
            return route.fulfill({
                json: answer("ChangeRequestSummaryOutput", {
                    ...summary,
                    status: "approved",
                    forecast_update: null,
                    change_follow_up: {
                        ...nobodyWrites,
                        all_day_reaches: true,
                    },
                }),
            });
        if (path.endsWith("/41/"))
            return route.fulfill({
                json: answer("ChangeRequestOutput", {
                    ...summary,
                    review_fingerprint: "fp-41",
                    production_items: [],
                }),
            });
        return route.fulfill({
            json: paged([answer("ChangeRequestSummaryOutput", summary)]),
        });
    });

    await page.goto("/app/w/1/inbox/");
    await page.getByRole("button", { name: "Onayla", exact: true }).click();

    await expect(
        page.getByText("planı giren kişiye siz haber verin"),
    ).toBeVisible();
    await expect(
        page.getByRole("link", { name: "20:00'ye kadar tekrar gönderimi aç" }),
    ).toHaveAttribute("href", `${plantPath}/settings/`);
});

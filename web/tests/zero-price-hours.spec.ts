import { accessibilityViolations } from "./support/accessibility";
import {
    answers,
    now,
    openPlant,
    serveOutageWrites,
    signIn,
} from "./support/plant-screens";
import { expect, test } from "./support/test";
import { user } from "./support/workspace";

// Another zone than the plant's: every time shown and saved is the plant's.
test.use({ timezoneId: "America/New_York" });

test.beforeEach(({ page }) => page.clock.setFixedTime(now));

for (const [
    language,
    line,
    link,
    save,
    start,
    startHour,
    end,
    endHour,
    reason,
    wholePlant,
    partial,
] of [
    [
        "en",
        "The price is zero tomorrow 09:00\u201312:00, 13:00\u201318:00; 41.20\u00a0MWh is expected. If the plant will stop, add a planned outage; otherwise the forecast stays the same.",
        "Add planned outage",
        "Save",
        "Start",
        "Start hour",
        "End",
        "End hour",
        "Reason",
        "The whole plant stops in these hours.",
        "report the outage on the day it starts",
    ],
    [
        "tr",
        "Yarın 09:00\u201312:00, 13:00\u201318:00 saatlerinde fiyat sıfır; 41,20\u00a0MWh bekleniyor. Santral duracaksa planlı kesinti ekleyin; eklemezseniz tahmin değişmez.",
        "Planlı kesinti ekle",
        "Kaydet",
        "Başlangıç",
        "Başlangıç saati",
        "Bitiş",
        "Bitiş saati",
        "Neden",
        "Santralin tamamı bu saatlerde durur.",
        "kesintiyi başladığı gün bildirin",
    ],
] as const)
    test(`the forecast page leads to a plan with tomorrow's zero-price hours (${language})`, async ({
        page,
    }) => {
        await page.setViewportSize({ width: 390, height: 844 });
        await signIn(page, { language });
        const server = await serveOutageWrites(page, answers(), [], {
            zeroPrice: true,
        });
        await openPlant(page);
        await expect(
            page.getByRole("status").filter({ hasText: line }),
        ).toBeVisible();
        expect(await accessibilityViolations(page)).toEqual([]);
        await page.getByRole("link", { name: link, exact: true }).click();

        const starts = page.getByLabel(start, { exact: true });
        const startHours = page.getByLabel(startHour, { exact: true });
        const ends = page.getByLabel(end, { exact: true });
        const endHours = page.getByLabel(endHour, { exact: true });
        await expect(starts).toHaveCount(2);
        await expect(starts.first()).toHaveValue("2026-11-11");
        await expect(startHours.first()).toHaveValue("09:00");
        await expect(ends.first()).toHaveValue("2026-11-11");
        await expect(endHours.first()).toHaveValue("12:00");
        await expect(starts.last()).toHaveValue("2026-11-11");
        await expect(startHours.last()).toHaveValue("13:00");
        await expect(page.getByLabel(reason, { exact: true })).toHaveValue(
            "price",
        );
        await expect(page.getByText(wholePlant, { exact: true })).toBeVisible();
        await expect(page.getByText(partial)).toHaveCount(0);
        await endHours.last().selectOption("17:00");
        await page.getByRole("button", { name: save, exact: true }).click();

        await expect.poll(() => server.writes.length).toBe(1);
        expect(server.writes[0]!.body).toMatchObject({
            kind: "price",
            effect: "plant_stopped",
            starts_at: "2026-11-11T06:00:00.000Z",
            ends_at: "2026-11-11T09:00:00.000Z",
            further_periods: [
                {
                    starts_at: "2026-11-11T10:00:00.000Z",
                    ends_at: "2026-11-11T14:00:00.000Z",
                },
            ],
        });
        await expect(starts).toHaveCount(0);
    });

test("the email's link opens nothing once there is no question", async ({
    page,
}) => {
    await signIn(page);
    await serveOutageWrites(page, answers());
    await page.goto("/app/w/1/plants/11/outages/#stop-hours-2026-11-11");
    await expect(
        page.getByRole("button", { name: "Plan an outage", exact: true }),
    ).toBeVisible();
    await expect(page.getByLabel("Start", { exact: true })).toHaveCount(0);
});

test("yesterday's email does not open today's question", async ({ page }) => {
    await signIn(page);
    await serveOutageWrites(page, answers(), [], { zeroPrice: true });
    await page.goto("/app/w/1/plants/11/outages/#stop-hours-2026-11-10");
    await expect(
        page.getByRole("button", { name: "Plan an outage", exact: true }),
    ).toBeVisible();
    await expect(page.getByLabel("Start", { exact: true })).toHaveCount(0);
});

test("a viewer proposes one period and is told of the others", async ({
    page,
}) => {
    await signIn(page, { role: "viewer" });
    await serveOutageWrites(page, answers(), [], {
        zeroPrice: true,
        member: true,
    });
    await page.goto("/app/w/1/plants/11/outages/#stop-hours-2026-11-11");
    await expect(page.getByLabel("Start", { exact: true })).toHaveValue(
        "2026-11-11",
    );
    await expect(page.getByLabel("Start hour", { exact: true })).toHaveValue(
        "09:00",
    );
    await expect(
        page.getByText("Send these hours separately: 13:00\u201318:00."),
    ).toBeVisible();
});

for (const way of ["password", "Google"] as const)
    test(`the email's link opens tomorrow's zero-price hours after a ${way} sign-in`, async ({
        page,
    }) => {
        await signIn(page);
        await serveOutageWrites(page, answers(), [], { zeroPrice: true });
        let signedIn = false;
        await page.route("**/api/session/", (route) =>
            route.fulfill({
                json: signedIn
                    ? {
                          user,
                          language: "en",
                          csrf_token: "signed-token",
                      }
                    : {
                          user: null,
                          language: "en",
                          csrf_token: "anonymous-token",
                      },
            }),
        );
        await page.route("**/api/auth/browser/v1/config", (route) =>
            route.fulfill({
                json: {
                    status: 200,
                    data: { socialaccount: { providers: [{ id: "google" }] } },
                },
            }),
        );
        await page.route(
            "**/api/auth/browser/v1/auth/provider/redirect",
            (route) =>
                route.fulfill({
                    status: 302,
                    headers: { location: "/app/?social_callback=1" },
                }),
        );
        for (const answered of ["provider/complete", "login"])
            await page.route(
                `**/api/auth/browser/v1/auth/${answered}`,
                (route) => {
                    signedIn = true;
                    return route.fulfill({
                        json: {
                            status: 200,
                            meta: { is_authenticated: true },
                        },
                    });
                },
            );
        const link = "/app/w/1/plants/11/outages/#stop-hours-2026-11-11";
        await page.goto(link);
        if (way === "Google")
            await page
                .getByRole("button", { name: "Sign in with Google" })
                .click();
        else {
            await page
                .getByLabel("Email", { exact: true })
                .fill("solar@example.test");
            await page
                .getByLabel("Password", { exact: true })
                .fill("Test-only-cobalt-79!");
            await page
                .locator("form")
                .getByRole("button", { name: "Sign in", exact: true })
                .click();
        }
        await expect(
            page
                .getByRole("button", { name: "Plan an outage", exact: true })
                .or(page.getByLabel("Start", { exact: true }).first()),
        ).toBeVisible();
        await expect(
            page.getByLabel("Start", { exact: true }).first(),
        ).toHaveValue("2026-11-11");
        await expect(
            page.getByLabel("Start hour", { exact: true }).first(),
        ).toHaveValue("09:00");
        await expect(page).toHaveURL(link);
    });

import { expect, test } from "./support/test";
import { errorBody } from "./support/errors";
import { asksBeforeLeaving } from "./support/leave";
import {
    activeOutage,
    now,
    openPlant,
    serveOutages,
    serveProduction,
    signIn,
    effectChoice,
    endChoice,
    writeTitle,
} from "./support/plant-screens";
import { answer, paged } from "./support/workspace";

test.use({ timezoneId: "Europe/Istanbul" });

test("an outage the server asks to confirm still asks before the page is left", async ({
    page,
}) => {
    await page.clock.setFixedTime(now);
    await signIn(page);
    await serveProduction(page, []);
    await serveOutages(page, []);
    await page.route("**/plants/21/outages/", (route) =>
        route.request().method() === "POST"
            ? route.fulfill({
                  status: 409,
                  json: {
                      code: "outage_update_confirmation_required",
                      message: "Confirmation required.",
                      changed_days: 40,
                      first_date: "2026-10-01",
                      last_date: "2026-11-09",
                  },
              })
            : route.fallback(),
    );
    const asked: string[] = [];
    page.on("dialog", (dialog) => {
        asked.push(dialog.type());
        void dialog.dismiss();
    });
    await openPlant(page, "Outages");
    await page
        .getByRole("button", { name: "Report outage", exact: true })
        .click();
    const editor = page.getByRole("region", { name: "Report outage" });
    await effectChoice(editor, "reduced_capacity").check();
    await writeTitle(editor, "Grid fault");
    await endChoice(editor, "unknown").check();
    await editor.getByLabel("Panel capacity still in service (MWp)").fill("4");
    await editor.getByLabel("Start", { exact: true }).fill("2026-10-01T00:00");
    expect(await asksBeforeLeaving(page)).toBe(true);
    await editor
        .locator("form")
        .getByRole("button", { name: "Save", exact: true })
        .click();
    await expect(
        editor.getByText(/updates the forecasts of 40 days/),
    ).toBeVisible();
    await expect(editor.getByLabel("Title", { exact: true })).toHaveValue(
        "Grid fault",
    );
    expect.soft(await asksBeforeLeaving(page)).toBe(true);
    await page.getByRole("button", { name: "Production", exact: true }).click();
    await expect.soft.poll(() => asked).toEqual(["beforeunload"]);
    await expect(editor.getByLabel("Title", { exact: true })).toHaveValue(
        "Grid fault",
    );
});

for (const [language, role, text] of [
    [
        "tr",
        "admin",
        {
            section: "Kesintiler",
            report: "Kesinti bildir",
            save: "Kaydet",
            question: /40 günün tahminini/,
            unknown: "Sonuç bilinmiyor",
            repeat: /yeniden gönderebilirsiniz/,
            overlap: "Başka bir kesintiyle çakışıyor.",
        },
    ],
    [
        "en",
        "viewer",
        {
            section: "Outages",
            report: "Report outage",
            save: "Send for approval",
            question: /forecasts of 40 days/,
            unknown: "Outcome unknown",
            repeat: /you can send it again/,
            overlap: "Overlaps another outage.",
        },
    ],
] as const)
    test(`an outage confirmed for many days marks what is refused and survives a lost answer in ${language}`, async ({
        page,
    }) => {
        await page.setViewportSize({ width: 390, height: 844 });
        await page.clock.setFixedTime(now);
        await signIn(page, { language, role });
        await page.route("**/plants/21/outages/", (route) =>
            route.request().method() === "GET"
                ? route.fulfill({
                      json: answer("IncidentPage", {
                          ...paged([]),
                          can_propose: role === "viewer",
                          proposal_unavailable_reason:
                              role === "admin" ? "admin_edits_directly" : null,
                      }),
                  })
                : route.fallback(),
        );
        const sent: Record<string, unknown>[] = [];
        const confirmed = ["refused", "lost", "saved"];
        await page.route(
            role === "admin"
                ? "**/plants/21/outages/"
                : "**/plants/21/change-requests/incidents/",
            (route) => {
                if (route.request().method() !== "POST")
                    return route.fallback();
                const body = route.request().postDataJSON() as Record<
                    string,
                    unknown
                >;
                sent.push(body);
                if (!body.confirm_large_update)
                    return route.fulfill({
                        status: 409,
                        json: {
                            code: "outage_update_confirmation_required",
                            message: "Confirmation required.",
                            changed_days: 40,
                            first_date: "2026-10-01",
                            last_date: "2026-11-09",
                        },
                    });
                const outcome = confirmed.shift();
                if (outcome === "lost") return route.abort("failed");
                if (outcome === "refused")
                    return route.fulfill({
                        status: 400,
                        json: errorBody("invalid_request", text.overlap, {
                            fields: { starts_at: text.overlap },
                        }),
                    });
                return route.fulfill({
                    status: 201,
                    json:
                        role === "admin"
                            ? activeOutage
                            : { id: 9, status: "pending", kind: "incident" },
                });
            },
        );
        await openPlant(page, text.section);
        await page
            .getByRole("button", { name: text.report, exact: true })
            .click();
        const editor = page.getByRole("region", { name: text.report });
        await effectChoice(editor, "plant_stopped").check();
        await endChoice(editor, "unknown").check();
        await editor.locator('[name="kind"]').selectOption("grid");
        const start = editor.locator('input[name="starts_at"]');
        await start.fill("2026-10-01T08:00");
        const save = editor
            .locator("form")
            .getByRole("button", { name: text.save, exact: true });
        const question = editor
            .locator(".notice")
            .filter({ hasText: text.question });
        const confirm = question.getByRole("button", {
            name: text.save,
            exact: true,
        });
        const alert = editor.getByRole("alert");

        await save.click();
        await confirm.click();
        await expect(alert).toBeFocused();
        await expect(alert).toContainText(text.overlap);
        await expect(question).toHaveCount(0);
        await expect(editor.locator(".field-error")).toHaveText(text.overlap);
        await alert.getByRole("button").click();
        await expect(start).toBeFocused();

        await start.fill("2026-10-02T08:00");
        await save.click();
        await confirm.click();
        await expect(alert).toHaveCount(1);
        await expect(alert).toBeFocused();
        await expect(alert).toContainText(text.unknown);
        await expect(alert).toContainText(text.repeat);
        await expect(start).toHaveValue("2026-10-02T08:00");

        await confirm.click();
        await expect(editor).toHaveCount(0);
        expect(sent.map((body) => !!body.confirm_large_update)).toEqual([
            false,
            true,
            false,
            true,
            true,
        ]);
        const keys = sent.map((body) => body.idempotency_key);
        expect(keys[4]).toBeTruthy();
        expect(keys[4]).toBe(keys[3]);
        expect(keys[3]).not.toBe(keys[1]);
    });

import { accessibilityViolations } from "./support/accessibility";
import { plantPath } from "./support/forecast-series";
import {
    activeOutage,
    answers,
    now,
    openPlant,
    serveOutageProposals,
    serveOutageWrites,
    signIn,
    effectChoice,
    endChoice,
} from "./support/plant-screens";
import { expect, test, type Page } from "./support/test";
import { answer, paged } from "./support/workspace";

const texts = {
    en: {
        section: "Outages",
        report: "Report outage",
        save: "Save",
        end: "End",
        moment: "End day and time",
        help: "Enter your estimate; correct it if it changes.",
        full: "Full outage",
        unaffected: "This outage does not affect tomorrow's forecast.",
        zero: "Tomorrow's forecast is 0 MWh because of this outage.",
        told: "If the forecast changes enough, a new email leaves by 15:25.",
        toldOfToday:
            "If today's remaining hours change enough, a new email leaves by 15:25.",
        show: "View forecast",
        asked: "The plant counts as running again since 10 Nov 2026, 11:00. Still stopped?",
        reopened:
            "No production was seen after 10 Nov 2026, 11:00. The outage counts as going on.",
        change: "Change the time",
        newEnd: "Enter a new end",
        still: "Still stopped",
        running: "No, it is running",
        resumed: "Production resumed",
    },
    tr: {
        section: "Kesintiler",
        report: "Kesinti bildir",
        save: "Kaydet",
        end: "Bitiş",
        moment: "Bitiş günü ve saati",
        help: "Tahmininizi yazın, değişirse düzeltirsiniz.",
        full: "Tam kesinti",
        unaffected: "Yarının tahmini bu kesintiden etkilenmez.",
        zero: "Yarının tahmini bu kesinti yüzünden 0 MWh.",
        told: "Tahmin yeterince değişirse en geç 15:25'te yeni e-posta gider.",
        toldOfToday:
            "Bugünün kalan saatleri yeterince değişirse en geç 15:25'te yeni e-posta gider.",
        show: "Tahmini göster",
        asked: "Santral 10 Kasım 2026, 11:00 itibarıyla yeniden çalışıyor sayılıyor. Hâlâ duruyor mu?",
        reopened:
            "10 Kasım 2026, 11:00 sonrasında üretim görülmedi. Kesinti sürüyor sayılıyor.",
        change: "Saati değiştir",
        newEnd: "Yeni bitiş gir",
        still: "Hâlâ duruyor",
        running: "Hayır, çalışıyor",
        resumed: "Üretim başladı",
    },
} as const;
const languages = ["tr", "en"] as const;
const yesterdaysStop = {
    ...activeOutage,
    status: "resolved",
    planned: true,
    starts_at: "2026-11-09T07:00:00Z",
    ends_at: "2026-11-10T08:00:00Z",
    open_loss_question: "ran_over",
} as const;
const followUp = {
    email: "update",
    leaves_at: "15:25",
    files_plan: true,
    all_day_reaches: false,
    misses_open_hours: false,
} as const;

test.use({ timezoneId: "America/New_York" });
test.beforeEach(async ({ page }) => {
    await page.clock.setFixedTime(now);
    await page.setViewportSize({ width: 390, height: 844 });
});

async function reportStop(
    page: Page,
    { section, report }: { section: string; report: string } = texts.en,
) {
    await openPlant(page, section);
    await page.getByRole("button", { name: report, exact: true }).click();
    const form = page.getByRole("region", { name: report });
    await effectChoice(form, "plant_stopped").check();
    await form.locator('[name="kind"]').selectOption("grid");
    return form;
}

for (const language of languages)
    for (const known of [true, false])
        test(`a report states ${known ? "its estimated end" : "that its end is not known"} and what the forecast makes of it (${language})`, async ({
            page,
        }) => {
            const text = texts[language];
            await signIn(page, { language });
            await serveOutageWrites(page, answers());
            await page.route("**/plants/21/outages/", async (route) => {
                if (route.request().method() === "GET") return route.fallback();
                const { starts_at, ends_at } = route.request().postDataJSON();
                await route.fulfill({
                    status: 201,
                    json: {
                        ...activeOutage,
                        starts_at,
                        ends_at,
                        forecast_update: null,
                        change_follow_up: followUp,
                        tomorrow_forecast: known ? "unaffected" : "zero",
                    },
                });
            });
            const form = await reportStop(page, text);
            const end = form.getByRole("group", { name: text.end });
            const moment = form.getByLabel(text.moment, { exact: true });
            const save = form.getByRole("button", {
                name: text.save,
                exact: true,
            });
            await expect(end.getByRole("radio", { checked: true })).toHaveCount(
                0,
            );
            await expect(moment).toHaveCount(0);
            await expect(end).toContainText(text.help);
            await save.click();
            await expect(end).toBeVisible();
            expect(await accessibilityViolations(page)).toEqual([]);

            if (known) {
                await endChoice(form, "given").check();
                await expect(moment).toHaveValue("2026-11-10T16:00");
                await moment.fill("2026-11-10T19:00");
            } else {
                await endChoice(form, "unknown").check();
                await expect(moment).toHaveCount(0);
                await expect(end).not.toContainText(text.help);
            }
            const sent = page.waitForRequest(
                (request) =>
                    request.method() === "POST" &&
                    request.url().endsWith("/outages/"),
            );
            await save.click();

            expect((await sent).postDataJSON()).toMatchObject({
                effect: "plant_stopped",
                starts_at: now.toISOString(),
                ends_at: known ? "2026-11-10T16:00:00.000Z" : null,
            });
            const receipt = page.locator("[data-screen-status] .notice");
            await expect(receipt.locator("p")).toHaveText([
                `${known ? text.unaffected : text.zero} ${text.show}`,
                known ? text.toldOfToday : text.told,
            ]);
            await expect(
                receipt.getByRole("link", { name: text.show }),
            ).toHaveAttribute("href", `${plantPath}/forecast/?date=2026-11-11`);
        });

test("a stop reported with its return tomorrow is no planned outage and ends in one step", async ({
    page,
}) => {
    await signIn(page);
    await serveOutageWrites(page, answers());
    const form = await reportStop(page);
    await form.getByLabel("Start", { exact: true }).fill("2026-11-10T09:00");
    await endChoice(form, "given").check();
    await form
        .getByLabel("End day and time", { exact: true })
        .fill("2026-11-11T11:00");
    await form.getByRole("button", { name: "Save", exact: true }).click();

    const card = page.getByRole("article");
    await expect(card.getByText("Full outage", { exact: true })).toBeVisible();
    await expect(
        card.getByRole("button", { name: "Production resumed", exact: true }),
    ).toBeVisible();
});

test("a stated end before the start is refused at its field", async ({
    page,
}) => {
    await signIn(page);
    const { writes } = await serveOutageWrites(page, answers());
    const form = await reportStop(page);
    await endChoice(form, "given").check();
    const end = form.getByLabel("End day and time", { exact: true });
    await end.fill("2026-11-10T09:00");
    await form.getByRole("button", { name: "Save", exact: true }).click();
    await expect(end).toHaveAccessibleDescription(
        "Choose an end after the start. 10 November 2026",
    );
    expect(writes).toEqual([]);
});

test("a member's proposal carries the stated end", async ({ page }) => {
    await signIn(page, { role: "viewer" });
    const proposals = await serveOutageProposals(page, answers());
    const form = await reportStop(page);
    await endChoice(form, "given").check();
    await form
        .getByRole("button", { name: "Send for approval", exact: true })
        .click();
    await expect.poll(() => proposals.requests.length).toBe(1);
    expect(proposals.requests[0]).toMatchObject({
        action: "create",
        values: {
            effect: "plant_stopped",
            ends_at: "2026-11-10T13:00:00.000Z",
        },
    });
});

async function serveOne(
    page: Page,
    before: typeof activeOutage,
    after: typeof activeOutage,
    answered: object = {},
) {
    const sent: { path: string; body: Record<string, unknown> }[] = [];
    await page.route("**/plants/21/outages/**", (route) => {
        if (route.request().method() === "GET")
            return route.fulfill({
                json: answer("IncidentPage", {
                    ...paged([sent.length ? after : before]),
                    can_propose: false,
                    proposal_unavailable_reason: "admin_edits_directly",
                }),
            });
        sent.push({
            path: new URL(route.request().url()).pathname
                .split("/")
                .slice(-2)[0]!,
            body: route.request().postDataJSON(),
        });
        return route.fulfill({ json: { ...after, ...answered } });
    });
    return sent;
}

for (const language of languages)
    test(`a stop that returned as stated is confirmed in one press (${language})`, async ({
        page,
    }) => {
        const text = texts[language];
        await signIn(page, { language });
        const sent = await serveOne(page, yesterdaysStop, {
            ...yesterdaysStop,
            open_loss_question: null,
        });
        await openPlant(page, text.section);
        const card = page.getByRole("article");
        await expect(card.getByText(text.asked, { exact: true })).toBeVisible();
        expect(await accessibilityViolations(page)).toEqual([]);
        await card
            .getByRole("button", { name: text.running, exact: true })
            .click();

        await expect(card.getByText(text.asked, { exact: true })).toHaveCount(
            0,
        );
        expect(sent).toEqual([
            {
                path: "resolve",
                body: {
                    expected_revision: 1,
                    ends_at: yesterdaysStop.ends_at,
                },
            },
        ]);
    });

for (const language of languages)
    test(`a stop that runs over gets another end beside its question (${language})`, async ({
        page,
    }) => {
        const text = texts[language];
        await signIn(page, { language });
        const ends_at = "2026-11-10T14:00:00.000Z";
        const sent = await serveOne(page, yesterdaysStop, {
            ...yesterdaysStop,
            revision: 2,
            status: "active",
            ends_at,
            open_loss_question: null,
        });
        await openPlant(page, text.section);
        const card = page.getByRole("article");
        await card
            .getByRole("button", { name: text.change, exact: true })
            .click();
        const moment = card.getByLabel(text.moment, { exact: true });
        await expect(moment).toHaveValue("2026-11-10T16:00");
        // The button beside it says that the end is not known.
        await expect(endChoice(card, "unknown")).toHaveCount(0);
        await moment.fill("2026-11-10T17:00");
        await card
            .getByRole("button", { name: text.save, exact: true })
            .click();

        await expect(card.getByText(text.asked, { exact: true })).toHaveCount(
            0,
        );
        expect(sent).toHaveLength(1);
        expect(sent[0]!.body).toMatchObject({
            expected_revision: 1,
            effect: "plant_stopped",
            starts_at: yesterdaysStop.starts_at,
            ends_at,
        });
    });

for (const language of languages)
    test(`Forecast shows the stated end of a running stop and moves it (${language})`, async ({
        page,
    }) => {
        const text = texts[language];
        await signIn(page, { language });
        const running = {
            ...activeOutage,
            planned: true,
            ends_at: "2026-11-11T08:00:00Z",
        };
        const sent = await serveOne(page, running, {
            ...running,
            revision: 2,
            ends_at: "2026-11-11T10:00:00Z",
        });
        await openPlant(page);
        const loss = page.getByRole("group", { name: activeOutage.title });
        await expect(loss).toContainText(
            language === "en"
                ? "End: 11 Nov 2026, 11:00."
                : "Bitiş: 11 Kasım 2026, 11:00.",
        );
        await loss
            .getByRole("button", { name: text.change, exact: true })
            .click();
        await expect(endChoice(loss, "given")).toBeChecked();
        const moment = loss.getByLabel(text.moment, { exact: true });
        await expect(moment).toHaveValue("2026-11-11T11:00");
        await moment.fill("2026-11-11T13:00");
        await loss
            .getByRole("button", { name: text.save, exact: true })
            .click();
        await expect(loss).toContainText("13:00");
        expect(sent[0]!.body).toMatchObject({
            ends_at: "2026-11-11T10:00:00.000Z",
        });
    });

for (const language of languages)
    test(`a stop that readings opened again says why and takes a new end (${language})`, async ({
        page,
    }) => {
        const text = texts[language];
        await signIn(page, { language });
        const reopened = {
            ...yesterdaysStop,
            revision: 2,
            status: "active",
            planned: false,
            ends_at: null,
            open_loss_question: "reopened",
            open_loss_reopened_from: yesterdaysStop.ends_at,
        } as const;
        const sent = await serveOne(page, reopened, {
            ...reopened,
            revision: 3,
            ends_at: "2026-11-10T13:00:00.000Z",
            open_loss_question: null,
            open_loss_reopened_from: null,
        });
        await openPlant(page, text.section);
        const card = page.getByRole("article");
        await expect(
            card.getByText(text.reopened, { exact: true }),
        ).toBeVisible();
        await expect(card.locator(".notice + .button-group button")).toHaveText(
            [text.newEnd, text.resumed],
        );
        await card
            .getByRole("button", { name: text.newEnd, exact: true })
            .click();
        await card
            .getByRole("button", { name: text.save, exact: true })
            .click();
        await expect(
            card.getByText(text.reopened, { exact: true }),
        ).toHaveCount(0);
        expect(sent[0]!.body).toMatchObject({
            expected_revision: 2,
            ends_at: "2026-11-10T13:00:00.000Z",
        });
    });

for (const language of languages)
    test(`the morning after asks once whether the plant runs (${language})`, async ({
        page,
    }) => {
        const text = texts[language];
        await signIn(page, { language });
        const ended = yesterdaysStop;
        const reopened = {
            ...ended,
            revision: 2,
            status: "active",
            planned: false,
            ends_at: null,
            open_loss_question: null,
            open_loss_next_ask_on: "2026-11-17",
            open_loss_answer_id: 5,
        } as const;
        const sent: unknown[] = [];
        await page.route("**/plants/21/outages/**", (route) => {
            if (route.request().method() === "GET")
                return route.fulfill({
                    json: answer("IncidentPage", {
                        ...paged([sent.length ? reopened : ended]),
                        can_propose: false,
                        proposal_unavailable_reason: "admin_edits_directly",
                    }),
                });
            sent.push(route.request().postDataJSON());
            return route.fulfill({
                json: {
                    ...reopened,
                    change_follow_up: followUp,
                    tomorrow_forecast: "zero",
                },
            });
        });
        await openPlant(page, text.section);
        const card = page.getByRole("article");
        await expect(card.getByText(text.asked, { exact: true })).toBeVisible();
        await expect(card.getByText(text.full, { exact: true })).toBeVisible();

        await card
            .getByRole("button", { name: text.still, exact: true })
            .click();

        await expect(card.getByText(text.asked, { exact: true })).toHaveCount(
            0,
        );
        await expect(
            page.getByText(`${text.zero} ${text.show}`, { exact: true }),
        ).toBeVisible();
        expect(sent).toEqual([
            {
                expected_revision: 1,
                question: "ran_over",
                previous_answer_id: null,
            },
        ]);
    });

test("the zero price leads to its own form and leaves the question about yesterday's stop", async ({
    page,
}) => {
    await signIn(page);
    await serveOutageWrites(page, answers(), [yesterdaysStop], {
        zeroPrice: true,
    });
    await openPlant(page);
    await page
        .getByRole("link", { name: "Add planned outage", exact: true })
        .click();

    await expect(page.getByLabel("Start", { exact: true }).first()).toHaveValue(
        "2026-11-11T09:00",
    );
    await page.getByRole("button", { name: "Close", exact: true }).click();

    const card = page.getByRole("article");
    await expect(card.getByText(texts.en.asked, { exact: true })).toBeVisible();
    await expect(
        card.getByRole("button", { name: texts.en.still, exact: true }),
    ).toBeVisible();
});

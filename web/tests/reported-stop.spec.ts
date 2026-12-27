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
} from "./support/plant-screens";
import { expect, test, type Page } from "./support/test";
import { answer, paged } from "./support/workspace";

const TONIGHT = "2026-11-10T21:00:00.000Z";
const texts = {
    en: {
        section: "Outages",
        report: "Report outage",
        save: "Save",
        question: "Will it be stopped tomorrow too?",
        no: "No, it runs tomorrow",
        yes: "Yes, the end is not known",
        full: "Full outage",
        unaffected: "This outage does not affect tomorrow's forecast.",
        zero: "Tomorrow's forecast is 0 MWh because of this outage.",
        told: "If the forecast changes enough, a new email leaves by 15:25.",
        toldOfToday:
            "If today's remaining hours change enough, a new email leaves by 15:25.",
        show: "View forecast",
        asked: "The plant counts as running again from today. Still stopped?",
        still: "Still stopped",
        resumed: "Production resumed",
    },
    tr: {
        section: "Kesintiler",
        report: "Kesinti bildir",
        save: "Kaydet",
        question: "Yarın da duracak mı?",
        no: "Hayır, yarın çalışır",
        yes: "Evet, ne zaman biteceği belli değil",
        full: "Tam kesinti",
        unaffected: "Yarının tahmini bu kesintiden etkilenmez.",
        zero: "Yarının tahmini bu kesinti yüzünden 0 MWh.",
        told: "Tahmin yeterince değişirse en geç 15:25'te yeni e-posta gider.",
        toldOfToday:
            "Bugünün kalan saatleri yeterince değişirse en geç 15:25'te yeni e-posta gider.",
        show: "Tahmini göster",
        asked: "Santral bugünden itibaren yeniden çalışıyor sayılıyor. Hâlâ duruyor mu?",
        still: "Hâlâ duruyor",
        resumed: "Üretim başladı",
    },
} as const;
const languages = ["tr", "en"] as const;
const yesterdaysStop = {
    ...activeOutage,
    status: "resolved",
    planned: true,
    starts_at: "2026-11-09T07:00:00Z",
    ends_at: "2026-11-09T21:00:00Z",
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
    await form.locator('[name="effect"]').selectOption("plant_stopped");
    await form.locator('[name="kind"]').selectOption("grid");
    return form;
}

for (const language of languages)
    for (const runs of [true, false])
        test(`a report says whether the plant ${runs ? "runs" : "stands"} tomorrow and what the forecast makes of it (${language})`, async ({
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
                        tomorrow_forecast: runs ? "unaffected" : "zero",
                    },
                });
            });
            const form = await reportStop(page, text);
            const question = form.getByRole("group", { name: text.question });
            const save = form.getByRole("button", {
                name: text.save,
                exact: true,
            });
            await expect(
                question.getByRole("radio", { checked: true }),
            ).toHaveCount(0);
            await save.click();
            await expect(question).toBeVisible();
            expect(await accessibilityViolations(page)).toEqual([]);

            await question
                .getByRole("radio", { name: runs ? text.no : text.yes })
                .check();
            const sent = page.waitForRequest(
                (request) =>
                    request.method() === "POST" &&
                    request.url().endsWith("/outages/"),
            );
            await save.click();

            expect((await sent).postDataJSON()).toMatchObject({
                effect: "plant_stopped",
                ends_at: runs ? TONIGHT : null,
            });
            const receipt = page.locator("[data-screen-status] .notice");
            await expect(receipt.locator("p")).toHaveText([
                `${runs ? text.unaffected : text.zero} ${text.show}`,
                runs ? text.toldOfToday : text.told,
            ]);
            await expect(
                receipt.getByRole("link", { name: text.show }),
            ).toHaveAttribute("href", `${plantPath}/forecast/?date=2026-11-11`);
        });

test("the answer means the night in which it was given, also when it is sent again after midnight", async ({
    page,
}) => {
    await signIn(page);
    const { writes } = await serveOutageWrites(page, answers("drop"));
    const form = await reportStop(page);
    await form.getByLabel("Start", { exact: true }).fill("2026-11-09T22:00");
    await page.clock.setFixedTime("2026-11-10T20:59:00Z");
    await form.getByRole("radio", { name: texts.en.no }).check();
    await page.clock.setFixedTime("2026-11-10T21:01:00Z");
    const save = form.getByRole("button", { name: "Save", exact: true });
    await save.click();
    await expect(form.getByRole("radio", { name: texts.en.no })).toBeChecked();
    await save.click();

    await expect.poll(() => writes.length).toBe(2);
    const [first, again] = writes.map(({ body }) => body);
    expect(first).toMatchObject({ ends_at: TONIGHT });
    expect(again).toEqual(first);
});

test("a stop reported with its return tomorrow is no planned outage and ends in one step", async ({
    page,
}) => {
    await signIn(page);
    await serveOutageWrites(page, answers());
    const form = await reportStop(page);
    await form.getByLabel("Start", { exact: true }).fill("2026-11-10T09:00");
    await form.getByRole("radio", { name: texts.en.no }).check();
    await form.getByRole("button", { name: "Save", exact: true }).click();

    const card = page.getByRole("article");
    await expect(card.getByText("Full outage", { exact: true })).toBeVisible();
    await expect(
        card.getByRole("button", { name: "Production resumed", exact: true }),
    ).toBeVisible();
});

test("only a full stop that began today or yesterday and has no end is asked about", async ({
    page,
}) => {
    await signIn(page);
    await serveOutageWrites(page, answers());
    const form = await reportStop(page);
    const question = form.getByRole("group", { name: texts.en.question });
    const start = form.getByLabel("Start", { exact: true });
    const end = form.getByLabel("End (optional)", { exact: true });

    await expect(question).toBeVisible();
    await start.fill("2026-11-09T23:00");
    await expect(question).toBeVisible();
    await start.fill("2026-11-08T23:00");
    await expect(question).toHaveCount(0);
    await start.fill("2026-11-10T09:00");
    await end.fill("2026-11-10T14:00");
    await expect(question).toHaveCount(0);
    await end.fill("");
    await expect(question).toBeVisible();
    await form.locator('[name="effect"]').selectOption("unknown");
    await expect(question).toHaveCount(0);
});

test("an edit of an open stop asks nothing about tomorrow", async ({
    page,
}) => {
    await signIn(page);
    await serveOutageWrites(page, answers(), [
        { ...activeOutage, starts_at: "2026-11-10T06:00:00Z" },
    ]);
    await openPlant(page, "Outages");
    await page
        .getByRole("button", { name: "Edit outage", exact: true })
        .click();
    await expect(page.getByLabel("Start", { exact: true })).toBeVisible();
    await expect(page.getByRole("radio")).toHaveCount(0);
});

test("a member's proposal carries the answer", async ({ page }) => {
    await signIn(page, { role: "viewer" });
    const proposals = await serveOutageProposals(page, answers());
    const form = await reportStop(page);
    await form.getByRole("radio", { name: texts.en.no }).check();
    await form
        .getByRole("button", { name: "Send for approval", exact: true })
        .click();
    await expect.poll(() => proposals.requests.length).toBe(1);
    expect(proposals.requests[0]).toMatchObject({
        action: "create",
        values: { effect: "plant_stopped", ends_at: TONIGHT },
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
        await expect(
            card.getByRole("button", { name: text.resumed }),
        ).toHaveCount(0);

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
        "2026-11-11",
    );
    await expect(
        page.getByLabel("Start hour", { exact: true }).first(),
    ).toHaveValue("09:00");
    await page.getByRole("button", { name: "Close", exact: true }).click();

    const card = page.getByRole("article");
    await expect(card.getByText(texts.en.asked, { exact: true })).toBeVisible();
    await expect(
        card.getByRole("button", { name: texts.en.still, exact: true }),
    ).toBeVisible();
});

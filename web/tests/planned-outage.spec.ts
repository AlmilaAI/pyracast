import { expect, test, type Page } from "./support/test";
import { accessibilityViolations } from "./support/accessibility";
import {
    publishedForecast,
    routeHourlyForecast,
} from "./support/forecast-series";
import { asksBeforeLeaving } from "./support/leave";
import { answer, paged, plant, region } from "./support/workspace";
import {
    activeOutage,
    answers,
    now,
    openPlant,
    serveOutageProposals,
    serveOutageWrites,
    signIn,
} from "./support/plant-screens";

test.use({ timezoneId: "America/New_York" });

const plannedOutage = {
    ...activeOutage,
    kind: "maintenance",
    title: "",
    status: "planned",
    planned: true,
    starts_at: "2026-11-11T07:00:00Z",
    ends_at: "2026-11-11T11:00:00Z",
} as const;

test.beforeEach(({ page }) => page.clock.setFixedTime(now));

async function planOutage(page: Page) {
    await page
        .getByRole("button", { name: "Plan an outage", exact: true })
        .click();
}

const times = (page: Page, name: "Start" | "End") =>
    page.getByLabel(name, { exact: true });

const hours = (page: Page, name: "Start" | "End") =>
    page.getByLabel(`${name} hour`, { exact: true });

async function fillHour(
    page: Page,
    name: "Start" | "End",
    value: string,
    index = 0,
) {
    if (!value) {
        await times(page, name).nth(index).fill("");
        return;
    }
    const [day, hour] = value.split("T");
    await times(page, name).nth(index).fill(day!);
    if (hour) await hours(page, name).nth(index).selectOption(hour);
}

async function expectHour(
    page: Page,
    name: "Start" | "End",
    value: string,
    index = 0,
) {
    const [day, hour] = value.split("T");
    await expect(times(page, name).nth(index)).toHaveValue(day!);
    await expect(hours(page, name).nth(index)).toHaveValue(hour!);
}

const wholePlant = (page: Page) =>
    page.getByRole("radio", { name: "The whole plant", exact: true });

async function countStations(page: Page) {
    const counted = {
        ...plant,
        capacity: {
            ...plant.capacity,
            rows: [{ ...plant.capacity.rows[0], inverter_station_count: 28 }],
        },
    } as unknown as typeof plant;
    await page.route("**/api/tenants/1/sites/", (route) =>
        route.fulfill({
            json: answer(
                "PaginatedSiteOutputList",
                paged([{ ...region, plant: counted }]),
            ),
        }),
    );
    await page.route("**/regions/11/plants/", (route) =>
        route.fulfill({ json: paged([counted]) }),
    );
}

const stationJob: typeof activeOutage = {
    ...plannedOutage,
    planned: false,
    effect: "stations_out",
    stations_out: [3, 4, 9],
    starts_at: "2026-11-10T21:00:00Z",
    ends_at: "2026-11-12T21:00:00Z",
};

test("an administrator plans two intervals of tomorrow and sees them in plant time", async ({
    page,
}) => {
    await signIn(page);
    const server = await serveOutageWrites(page, answers());
    await page.setViewportSize({ width: 390, height: 844 });
    await openPlant(page, "Outages");
    await planOutage(page);
    await expect(page.getByLabel("Title")).toHaveCount(0);
    await expect(wholePlant(page)).toBeChecked();
    await expect(times(page, "Start")).toHaveAttribute("min", "2026-11-10");
    await expect(times(page, "Start")).toHaveAttribute("max", "2026-11-24");
    await expect(times(page, "End")).toHaveAttribute("max", "2026-11-25");
    await page.getByLabel("Reason").selectOption({ label: "Low price" });
    await fillHour(page, "Start", "2026-11-11T10:00");
    await expectHour(page, "End", "2026-11-11T11:00");
    const another = page.getByRole("button", { name: "Add another time" });
    await another.click();
    await expectHour(page, "Start", "2026-11-11T12:00", 1);
    await fillHour(page, "End", "2026-11-11T15:00", 1);
    await another.click();
    await page.getByRole("button", { name: "Remove" }).last().click();
    expect(await accessibilityViolations(page)).toEqual([]);
    await page.getByRole("button", { name: "Save", exact: true }).click();

    await expect(
        page.getByRole("heading", { name: "Low price", exact: true }),
    ).toHaveCount(2);
    await expect(page.getByText("Planned", { exact: true })).toHaveCount(2);
    await expect(
        page.getByText("Planned full outage", { exact: true }),
    ).toHaveCount(2);
    await page
        .getByRole("button", { name: "Edit outage", exact: true })
        .first()
        .click();
    await expect(wholePlant(page)).toBeChecked();
    expect(server.writes).toHaveLength(1);
    expect(server.writes[0]!.body).toMatchObject({
        kind: "price",
        title: "",
        effect: "plant_stopped",
        starts_at: "2026-11-11T07:00:00.000Z",
        ends_at: "2026-11-11T08:00:00.000Z",
        further_periods: [
            {
                starts_at: "2026-11-11T09:00:00.000Z",
                ends_at: "2026-11-11T12:00:00.000Z",
            },
        ],
    });
});

test("a plan whose end passed while its form was open is not saved as an outage", async ({
    page,
}) => {
    await signIn(page);
    const server = await serveOutageWrites(page, answers());
    await openPlant(page, "Outages");
    await planOutage(page);
    await fillHour(page, "Start", "2026-11-10T15:00");
    await expectHour(page, "End", "2026-11-10T16:00");
    await page.clock.setFixedTime(new Date("2026-11-10T13:05:00Z"));
    await page.getByRole("button", { name: "Save", exact: true }).click();
    await expect(
        page
            .getByRole("alert")
            .filter({ hasText: "This end has already passed." }),
    ).toBeVisible();
    expect(server.writes).toEqual([]);
});

test("a planned outage is changed and cancelled in one step each", async ({
    page,
}) => {
    await signIn(page);
    const server = await serveOutageWrites(page, answers(), [plannedOutage]);
    await openPlant(page, "Outages");
    await expect(page.getByRole("button", { name: "End outage" })).toHaveCount(
        0,
    );
    await page
        .getByRole("button", { name: "Edit outage", exact: true })
        .click();
    await expect(
        page.getByRole("button", { name: "Add another time" }),
    ).toHaveCount(0);
    await expect(wholePlant(page)).toBeChecked();
    await fillHour(page, "End", "2026-11-11T09:00");
    await page.getByRole("button", { name: "Save", exact: true }).click();
    await expect(
        page
            .getByRole("alert")
            .filter({ hasText: "Choose an end after the start." }),
    ).toBeVisible();
    await fillHour(page, "End", "2026-11-11T16:00");
    await page.getByRole("button", { name: "Save", exact: true }).click();
    await expect.poll(() => server.outages()[0]!.revision).toBe(2);
    expect(server.outages()[0]).toMatchObject({
        status: "planned",
        starts_at: "2026-11-11T07:00:00Z",
        ends_at: "2026-11-11T13:00:00.000Z",
    });

    await page.getByText("Cancel planned outage", { exact: true }).click();
    await expect(page.getByRole("checkbox")).toHaveCount(0);
    await page
        .getByRole("button", { name: "Cancel planned outage", exact: true })
        .click();
    await expect(page.getByText("1 cancelled", { exact: true })).toBeVisible();
    expect(server.writes.at(-1)!.body).toMatchObject({ expected_revision: 2 });
});

for (const { outage, action } of [
    { outage: plannedOutage, action: "Cancel planned outage" },
    { outage: activeOutage, action: "Cancel this record" },
])
    test(`"${action}" offers no date to correct when a large update asks for confirmation`, async ({
        page,
    }) => {
        await signIn(page);
        await serveOutageWrites(page, answers(), [outage]);
        await page.route("**/api/**/outages/*/cancel/", (route) =>
            route.fulfill({
                status: 409,
                json: {
                    code: "outage_update_confirmation_required",
                    message: "Confirmation required.",
                    changed_days: 38,
                    first_date: "2026-10-01",
                    last_date: "2026-11-07",
                },
            }),
        );
        await openPlant(page, "Outages");
        await page.getByText(action, { exact: true }).click();
        const form = page.locator("details form");
        const submit = form.getByRole("button", { name: action, exact: true });
        await submit.click();
        const confirmation = page.locator(".notice").filter({
            hasText: "This change updates the forecasts of 38 days",
        });
        await expect(confirmation).toBeFocused();
        await expect(confirmation.getByRole("button")).toHaveText([action]);
        expect(await asksBeforeLeaving(page)).toBe(true);
    });

test("a planned outage keeps its second repeated hour when only its note changes", async ({
    page,
}) => {
    await signIn(page);
    await page.route("**/api/tenants/1/sites/", (route) =>
        route.fulfill({
            json: answer(
                "PaginatedSiteOutputList",
                paged([{ ...region, timezone: "Europe/Berlin", plant }]),
            ),
        }),
    );
    await page.clock.setFixedTime(new Date("2026-10-24T12:00:00Z"));
    const server = await serveOutageWrites(page, answers(), [
        {
            ...plannedOutage,
            starts_at: "2026-10-25T01:00:00Z",
            ends_at: "2026-10-25T03:00:00Z",
        },
    ]);
    await openPlant(page, "Outages");
    await page
        .getByRole("button", { name: "Edit outage", exact: true })
        .click();
    await expectHour(page, "Start", "2026-10-25T02:00");
    await page.getByLabel(/^Notes/).fill("Transformer");
    await page.getByRole("button", { name: "Save", exact: true }).click();
    await expect.poll(() => server.writes.length).toBe(1);
    expect(server.writes[0]!.body).toMatchObject({
        starts_at: "2026-10-25T01:00:00Z",
        ends_at: "2026-10-25T03:00:00Z",
        notes: "Transformer",
    });
});

test("a planned outage that has begun is ended like any other", async ({
    page,
}) => {
    await signIn(page);
    await serveOutageWrites(page, answers(), [
        {
            ...plannedOutage,
            status: "active",
            starts_at: "2026-11-10T10:00:00Z",
        },
    ]);
    await openPlant(page, "Outages");
    await expect(page.getByText("Ongoing", { exact: true })).toBeVisible();
    await expect(
        page.getByRole("button", { name: "End outage", exact: true }),
    ).toBeVisible();
});

test("a viewer proposes one planned interval", async ({ page }) => {
    await signIn(page, { role: "viewer" });
    const proposals = await serveOutageProposals(page, answers());
    await openPlant(page, "Outages");
    await page
        .getByRole("button", { name: "Plan an outage", exact: true })
        .click();
    await expect(wholePlant(page)).toBeChecked();
    await fillHour(page, "Start", "2026-11-11T10:00");
    await expect(
        page.getByRole("button", { name: "Add another time" }),
    ).toHaveCount(0);
    await page
        .getByRole("button", { name: "Send for approval", exact: true })
        .click();
    await expect.poll(() => proposals.requests.length).toBe(1);
    expect(proposals.requests[0]).toMatchObject({
        action: "create",
        values: {
            kind: "maintenance",
            effect: "plant_stopped",
            starts_at: "2026-11-11T07:00:00.000Z",
            ends_at: "2026-11-11T08:00:00.000Z",
        },
    });
    expect(proposals.direct).toEqual([]);
});

for (const [language, without, included, unknown] of [
    [
        "en",
        "Without full outage",
        "With planned full outage",
        "Outage impact is unknown.",
    ],
    [
        "tr",
        "Tam kesinti olmadan",
        "Planlı tam kesinti dahil",
        "Kesintinin üretime etkisi bilinmiyor.",
    ],
] as const) {
    test(`the forecast names a planned outage beside the day without it and a loss of unknown effect (${language})`, async ({
        page,
    }) => {
        await signIn(page, { language });
        await routeHourlyForecast(page, () => {
            const forecast = publishedForecast(60);
            return {
                ...forecast,
                outage_scenario: {
                    evaluated_at: now.toISOString(),
                    status: "planned",
                    incident_revision_ids: [1],
                    incidents: [
                        { id: 4, effect: "plant_stopped" },
                        { id: 7, effect: "unknown" },
                    ],
                    result: forecast.result,
                },
            };
        });
        await openPlant(page);
        for (const name of [without, included])
            await expect(
                page.locator(".day-total").getByText(name, { exact: true }),
            ).toBeVisible();
        const notice = page.getByRole("status").filter({ hasText: unknown });
        await expect(notice.getByRole("link")).toHaveAttribute(
            "href",
            /#outage-7$/,
        );
    });
}

for (const [name, from, day] of [
    ["a day later", "2026-11-11", "2026-11-12"],
    ["a day earlier", "2026-11-12", "2026-11-11"],
] as const)
    test(`a planned outage moved ${name} keeps its length`, async ({
        page,
    }) => {
        await signIn(page);
        const planned = {
            ...plannedOutage,
            starts_at: `${from}T06:00:00Z`,
            ends_at: `${from}T14:00:00Z`,
        };
        const server = await serveOutageWrites(page, answers(), [planned]);
        await openPlant(page, "Outages");
        await page
            .getByRole("button", { name: "Edit outage", exact: true })
            .click();
        await fillHour(page, "Start", `${day}T09:00`);
        await page.getByRole("button", { name: "Save", exact: true }).click();
        await expect.poll(() => server.writes.length).toBe(1);
        expect(server.writes[0]!.body).toMatchObject({
            starts_at: `${day}T06:00:00.000Z`,
            ends_at: `${day}T14:00:00.000Z`,
        });
    });

test("the end of a plan follows its start and stays where it was entered first", async ({
    page,
}) => {
    await signIn(page);
    await serveOutageWrites(page, answers());
    await openPlant(page, "Outages");
    await planOutage(page);
    await fillHour(page, "End", "2026-11-12T17:00");
    await fillHour(page, "Start", "2026-11-12T09:00");
    await expectHour(page, "End", "2026-11-12T17:00");
    await fillHour(page, "End", "2026-11-12T16:00");
    await fillHour(page, "Start", "");
    await expectHour(page, "End", "2026-11-12T16:00");
    await fillHour(page, "Start", "2026-11-13T10:00");
    await expectHour(page, "End", "2026-11-13T17:00");
});

for (const day of ["2026-11-11", "2026-11-13"])
    test(`a plan entered from its end keeps its length when moved to ${day}`, async ({
        page,
    }) => {
        await signIn(page);
        await serveOutageWrites(page, answers());
        await openPlant(page, "Outages");
        await planOutage(page);
        await fillHour(page, "End", "2026-11-12T17:00");
        await fillHour(page, "Start", "2026-11-12T01:00");
        await hours(page, "Start").selectOption("09:00");
        await expectHour(page, "End", "2026-11-12T17:00");
        await hours(page, "Start").blur();
        await fillHour(page, "Start", `${day}T09:00`);
        await expectHour(page, "End", `${day}T17:00`);
    });

test("a plan changed elsewhere and begun meanwhile keeps the typed end", async ({
    page,
}) => {
    await signIn(page);
    const planned = {
        ...plannedOutage,
        starts_at: "2026-11-10T13:00:00Z",
        ends_at: "2026-11-10T16:00:00Z",
    };
    await serveOutageWrites(page, answers(), [planned]);
    const sent: { ends_at: string; notes: string }[] = [];
    await page.route(`**/plants/21/outages/${planned.id}/`, (route) => {
        if (route.request().method() !== "PUT") return route.fallback();
        sent.push(route.request().postDataJSON());
        const current = {
            ...planned,
            title: "Changed meanwhile",
            revision: planned.revision + 1,
            status: "active",
        };
        return sent.length === 1
            ? route.fulfill({
                  status: 409,
                  json: answer("IncidentConflict", {
                      code: "incident_revision_changed",
                      message: "The outage changed in the meantime.",
                      current,
                  } as never),
              })
            : route.fulfill({ json: { ...current, revision: 3 } });
    });
    await openPlant(page, "Outages");
    await page
        .getByRole("button", { name: "Edit outage", exact: true })
        .click();
    await fillHour(page, "End", "2026-11-10T22:00");
    await page.clock.setFixedTime(new Date("2026-11-10T13:02:00Z"));
    await page.getByRole("button", { name: "Save", exact: true }).click();
    await expect(
        page.getByText("Try again to apply your change to the current version"),
    ).toBeVisible();
    await expect(page.locator('input[name="ends_at"]')).toHaveValue(
        "2026-11-10",
    );
    await expect(page.locator('select[name="end_hour"]')).toHaveValue("22:00");
    await page.getByRole("button", { name: "Save", exact: true }).click();
    await expect.poll(() => sent).toHaveLength(2);
    expect(sent[1]!.ends_at).toBe("2026-11-10T19:00:00.000Z");
});

for (const [language, text] of [
    [
        "en",
        {
            section: "Outages",
            plan: "Plan an outage",
            some: "Some stations",
            first: "First day",
            last: "Last day",
            stations: "Stations out",
            help: "These stations count as out for the whole of these days, even if the job takes a few hours.",
            choose: "Choose the stations that are out.",
            station: "Station",
            save: "Save",
            title: "Maintenance",
            card: "First day: 11 Nov 2026 · Last day: 12 Nov 2026",
            out: "Stations out: 3, 4, 9",
        },
    ],
    [
        "tr",
        {
            section: "Kesintiler",
            plan: "Planlı kesinti ekle",
            some: "Bazı istasyonlar",
            first: "İlk gün",
            last: "Son gün",
            stations: "Devre dışı istasyonlar",
            help: "İş birkaç saat sürse bile bu istasyonlar seçilen günlerin tamamında devre dışı sayılır.",
            choose: "Devre dışı olan istasyonları seçin.",
            station: "İstasyon",
            save: "Kaydet",
            title: "Bakım",
            card: "İlk gün: 11 Kasım 2026 · Son gün: 12 Kasım 2026",
            out: "Devre dışı istasyonlar: 3, 4, 9",
        },
    ],
] as const)
    test(`a job on some stations is entered for whole days ahead (${language})`, async ({
        page,
    }) => {
        await signIn(page, { language });
        await countStations(page);
        const server = await serveOutageWrites(page, answers());
        await page.setViewportSize({ width: 390, height: 844 });
        await openPlant(page, text.section);
        const form = page.getByRole("region", { name: text.plan });
        await page
            .getByRole("button", { name: text.plan, exact: true })
            .click();
        await form.getByRole("radio", { name: text.some, exact: true }).check();
        const first = form.getByLabel(text.first, { exact: true });
        const last = form.getByLabel(text.last, { exact: true });
        await expect(first).toHaveValue("2026-11-11");
        await expect(first).toHaveAttribute("min", "2026-11-10");
        await expect(last).toHaveAttribute("max", "2026-11-24");
        await first.fill("2026-11-12");
        await expect(last).toHaveValue("2026-11-12");
        await first.fill("2026-11-11");
        await expect(last).toHaveValue("2026-11-12");
        const stations = form.getByRole("group", { name: text.stations });
        await expect(stations).toContainText(text.help);
        const save = form.getByRole("button", { name: text.save, exact: true });
        await save.click();
        await expect(stations).toContainText(text.choose);
        expect(server.writes).toEqual([]);
        for (const number of [3, 4, 9])
            await stations
                .getByRole("checkbox", {
                    name: `${text.station} ${number}`,
                    exact: true,
                })
                .check();
        expect(await accessibilityViolations(page)).toEqual([]);
        await save.click();

        const card = page
            .getByRole("article")
            .filter({ has: page.getByRole("heading", { name: text.title }) });
        await expect(card.getByText(text.card, { exact: true })).toBeVisible();
        await expect(card.getByText(text.out, { exact: true })).toBeVisible();
        expect(server.writes).toHaveLength(1);
        expect(server.writes[0]!.body).toMatchObject({
            kind: "maintenance",
            effect: "stations_out",
            stations_out: [3, 4, 9],
            starts_at: "2026-11-10T21:00:00.000Z",
            ends_at: "2026-11-12T21:00:00.000Z",
        });
    });

test("a planned job keeps its stations through a change of what stops", async ({
    page,
}) => {
    await signIn(page);
    await countStations(page);
    const server = await serveOutageWrites(page, answers(), [stationJob]);
    await openPlant(page, "Outages");
    await page
        .getByRole("button", { name: "Edit outage", exact: true })
        .click();
    const last = page.getByLabel("Last day", { exact: true });
    await expect(last).toHaveValue("2026-11-12");
    await wholePlant(page).check();
    await expectHour(page, "End", "2026-11-13T00:00");
    await page.getByRole("radio", { name: "Some stations" }).check();
    await last.fill("2026-11-11");
    await page.getByRole("button", { name: "Save", exact: true }).click();
    await expect.poll(() => server.writes.length).toBe(1);
    expect(server.writes[0]!.body).toMatchObject({
        effect: "stations_out",
        stations_out: [3, 4, 9],
        starts_at: "2026-11-10T21:00:00.000Z",
        ends_at: "2026-11-11T21:00:00.000Z",
    });
});

test("a job that has begun ends early by its last day", async ({ page }) => {
    await signIn(page);
    await countStations(page);
    const server = await serveOutageWrites(page, answers(), [
        {
            ...stationJob,
            status: "active",
            starts_at: "2026-11-08T21:00:00Z",
            ends_at: "2026-11-13T21:00:00Z",
        },
    ]);
    await openPlant(page, "Outages");
    await expect(
        page.getByText("First day: 9 Nov 2026 · Last day: 13 Nov 2026", {
            exact: true,
        }),
    ).toBeVisible();
    await expect(
        page.getByRole("button", { name: "Back in service", exact: true }),
    ).toHaveCount(0);
    await page
        .getByRole("button", { name: "Edit outage", exact: true })
        .click();
    await expect(wholePlant(page)).toHaveCount(0);
    await expect(page.getByLabel("First day", { exact: true })).toHaveAttribute(
        "min",
        "2026-11-09",
    );
    await page.getByLabel("Last day", { exact: true }).fill("2026-11-09");
    await page.getByRole("button", { name: "Save", exact: true }).click();
    await expect.poll(() => server.writes.length).toBe(1);
    expect(server.writes[0]!.body).toMatchObject({
        effect: "stations_out",
        starts_at: "2026-11-08T21:00:00.000Z",
        ends_at: "2026-11-09T21:00:00.000Z",
    });
});

test("a job is extended on its last day", async ({ page }) => {
    await signIn(page);
    await countStations(page);
    const server = await serveOutageWrites(page, answers(), [
        {
            ...stationJob,
            status: "active",
            starts_at: "2026-11-08T21:00:00Z",
            ends_at: "2026-11-10T21:00:00Z",
        },
    ]);
    await openPlant(page, "Outages");
    await page
        .getByRole("button", { name: "Edit outage", exact: true })
        .click();
    const back = page.locator('input[name="ends_at"]');
    await expect(back).toHaveAttribute("max", "2026-11-25");
    await back.fill("2026-11-13");
    await page.getByRole("button", { name: "Save", exact: true }).click();
    await expect(
        page.getByText("First day: 9 Nov 2026 · Last day: 12 Nov 2026", {
            exact: true,
        }),
    ).toBeVisible();
    expect(server.writes[0]!.body).toMatchObject({
        effect: "stations_out",
        ends_at: "2026-11-12T21:00:00.000Z",
    });
});

for (const [language, section, question, still, tell] of [
    [
        "en",
        "Outages",
        "Counted as in service from today. Still out?",
        "Still out",
        "Do not count on an email about this today; tell the person who files the plan.",
    ],
    [
        "tr",
        "Kesintiler",
        "Bugünden itibaren devrede sayılıyor. Hâlâ devre dışı mı?",
        "Hâlâ devre dışı",
        "Bugün bunun için e-posta beklemeyin; planı giren kişiye siz haber verin.",
    ],
] as const)
    test(`the morning after a job asks whether it ran over (${language})`, async ({
        page,
    }) => {
        await signIn(page, { language });
        await countStations(page);
        const ended = {
            ...stationJob,
            status: "resolved",
            starts_at: "2026-11-08T21:00:00Z",
            ends_at: "2026-11-09T21:00:00Z",
            open_loss_question: "ran_over",
        } as const;
        const reopened = {
            ...ended,
            revision: 2,
            status: "active",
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
                    forecast_update: {
                        changed_days: 2,
                        first_date: "2026-11-10",
                        last_date: "2026-11-11",
                    },
                    change_follow_up: {
                        email: "none",
                        leaves_at: null,
                        files_plan: true,
                        all_day_reaches: false,
                    },
                },
            });
        });
        await openPlant(page, section);
        const card = page.getByRole("article");
        await expect(card.getByText(question, { exact: true })).toBeVisible();
        await card.getByRole("button", { name: still, exact: true }).click();
        await expect(card.getByText(question, { exact: true })).toHaveCount(0);
        await expect(page.getByText(tell, { exact: true })).toBeVisible();
        await expect(
            page.locator('.notice a[href*="/forecast/"]'),
        ).toHaveAttribute("href", /\?date=2026-11-11$/);
        expect(sent).toEqual([
            {
                expected_revision: 1,
                question: "ran_over",
                previous_answer_id: null,
            },
        ]);
    });

test("fixed-price plants hide low-price stops and planned hours accept whole hours only", async ({
    page,
}) => {
    await signIn(page, { language: "tr" });
    const yekdemPlant = {
        ...plant,
        regime: {
            revision: 1,
            rows: [
                {
                    entry: 1,
                    first_day: "2025-01-01",
                    state: "current",
                    licence_kind: "licensed",
                    licence_power_mwe: 50,
                    connection_power_mw: 50,
                    seller: "self",
                    seller_other: null,
                    scheme: "yekdem",
                    scheme_ends_on: "2026-11-20",
                    purchase_start: null,
                    grid_level: "transmission",
                    feeds_consumer_at_connection_point: null,
                    field_sources: {},
                    warnings: [],
                },
            ],
        },
    } as unknown as typeof plant;
    await page.route("**/api/tenants/1/sites/", (route) =>
        route.fulfill({
            json: answer(
                "PaginatedSiteOutputList",
                paged([{ ...region, plant: yekdemPlant }]),
            ),
        }),
    );
    await page.route("**/regions/11/plants/", (route) =>
        route.fulfill({ json: paged([yekdemPlant]) }),
    );
    await serveOutageWrites(page, answers());
    await page.setViewportSize({ width: 390, height: 844 });
    await openPlant(page, "Kesintiler");

    await page
        .getByRole("button", { name: "Planlı kesinti ekle", exact: true })
        .click();
    const reason = page.getByLabel("Neden", { exact: true });
    await expect(reason.locator('option[value="price"]')).toHaveCount(0);

    // Whole-hour select offers only 00:00..23:00 and clamps the 15th day end to 00:00.
    const startHour = page.getByLabel("Başlangıç saati", { exact: true });
    const endHour = page.getByLabel("Bitiş saati", { exact: true });
    const startOptions = await startHour
        .locator("option[value]:not([value=''])")
        .allTextContents();
    expect(startOptions).toHaveLength(24);
    expect(startOptions.every((value) => /^\d{2}:00$/.test(value))).toBe(true);

    await page.getByLabel("Başlangıç", { exact: true }).fill("2026-11-24");
    await startHour.selectOption("23:00");
    await expect(page.getByLabel("Bitiş", { exact: true })).toHaveValue(
        "2026-11-25",
    );
    await expect(endHour).toHaveValue("00:00");
    expect(await endHour.locator("option").allTextContents()).toEqual([
        "00:00",
    ]);
    // After YEKDEM ends (2026-11-24 > 2026-11-20), low-price stops become available again.
    await expect(reason.locator('option[value="price"]')).toHaveCount(1);

    // Report outage also hides low-price stops while YEKDEM is in force.
    await page.getByRole("button", { name: "Vazgeç", exact: true }).click();
    await page
        .getByRole("button", { name: "Kesinti bildir", exact: true })
        .click();
    await expect(
        page
            .getByLabel("Tür", { exact: true })
            .locator('option[value="price"]'),
    ).toHaveCount(0);
    expect(await accessibilityViolations(page)).toEqual([]);
});

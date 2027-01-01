import { expect, test, type Page } from "./support/test";
import { accessibilityViolations } from "./support/accessibility";
import {
    publishedForecast,
    routeHourlyForecast,
} from "./support/forecast-series";
import { asksBeforeLeaving } from "./support/leave";
import {
    answer,
    paged,
    plant,
    region,
    unlicensed800KwUnits,
} from "./support/workspace";
import {
    activeOutage,
    answers,
    effectChoice,
    endChoice,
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

async function report(page: Page) {
    await page
        .getByRole("button", { name: "Report outage", exact: true })
        .click();
    await effectChoice(page, "plant_stopped").check();
}

const moment = (page: Page, name: "Start" | "End day and time", index = 0) =>
    page.getByLabel(name, { exact: true }).nth(index);

const wholePlant = (page: Page) => effectChoice(page, "plant_stopped");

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

test("an administrator reports two stops of tomorrow and sees them in plant time", async ({
    page,
}) => {
    await signIn(page);
    const server = await serveOutageWrites(page, answers());
    await page.setViewportSize({ width: 390, height: 844 });
    await openPlant(page, "Outages");
    await report(page);
    const another = page.getByRole("button", { name: "Add another time" });
    await expect(another).toHaveCount(0);
    await moment(page, "Start").fill("2026-11-11T10:00");
    await expect(page.getByLabel("Reason")).toHaveValue("maintenance");
    await page.getByLabel("Reason").selectOption({ label: "Low price" });
    // A job ahead has a planned end: nobody is asked whether it is known.
    await expect(endChoice(page, "unknown")).toHaveCount(0);
    await expect(moment(page, "End day and time")).toHaveValue(
        "2026-11-11T11:00",
    );
    await another.click();
    await expect(moment(page, "Start", 1)).toHaveValue("2026-11-11T12:00");
    await moment(page, "End day and time", 1).fill("2026-11-11T15:00");
    await another.click();
    await page.getByRole("button", { name: "Remove" }).last().click();
    expect(await accessibilityViolations(page)).toEqual([]);
    await page.getByRole("button", { name: "Save", exact: true }).click();

    await expect(
        page.getByRole("heading", { name: "Stop at low prices", exact: true }),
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

test("a planned outage is changed and cancelled in one step each", async ({
    page,
}) => {
    await signIn(page);
    const server = await serveOutageWrites(page, answers(), [plannedOutage]);
    await openPlant(page, "Outages");
    await expect(
        page.getByRole("button", { name: "Production resumed" }),
    ).toHaveCount(0);
    await page
        .getByRole("button", { name: "Edit outage", exact: true })
        .click();
    await expect(
        page.getByRole("button", { name: "Add another time" }),
    ).toHaveCount(0);
    await expect(wholePlant(page)).toBeChecked();
    await moment(page, "End day and time").fill("2026-11-11T09:00");
    await page.getByRole("button", { name: "Save", exact: true }).click();
    await expect(
        page
            .getByRole("alert")
            .filter({ hasText: "Choose an end after the start." }),
    ).toBeVisible();
    await moment(page, "End day and time").fill("2026-11-11T16:00");
    await page.getByRole("button", { name: "Save", exact: true }).click();
    await expect.poll(() => server.outages()[0]!.revision).toBe(2);
    expect(server.outages()[0]).toMatchObject({
        status: "planned",
        starts_at: "2026-11-11T07:00:00.000Z",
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
    await expect(moment(page, "Start")).toHaveValue("2026-10-25T02:00");
    await page.getByText("Add a title or notes", { exact: true }).click();
    await page.getByLabel(/^Notes/).fill("Transformer");
    await page.getByRole("button", { name: "Save", exact: true }).click();
    await expect.poll(() => server.writes.length).toBe(1);
    expect(server.writes[0]!.body).toMatchObject({
        starts_at: "2026-10-25T01:00:00.000Z",
        ends_at: "2026-10-25T03:00:00.000Z",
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
        page.getByRole("button", { name: "Production resumed", exact: true }),
    ).toBeVisible();
});

test("a viewer proposes one stop ahead", async ({ page }) => {
    await signIn(page, { role: "viewer" });
    const proposals = await serveOutageProposals(page, answers());
    await openPlant(page, "Outages");
    await report(page);
    await moment(page, "Start").fill("2026-11-11T10:00");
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

for (const [language, shown, without, unknown, lines] of [
    [
        "en",
        "Forecast",
        "Without an outage",
        "An outage of unknown effect is not included in the forecast.",
        [
            "In service outside the full outage: 27/28 stations, 88.71 MWp",
            "2 inverter stations count as in service again from this day.",
        ],
    ],
    [
        "tr",
        "Tahmin",
        "Kesintisiz",
        "Etkisi bilinmeyen kesinti tahmine dahil değil.",
        [
            "Tam kesinti dışında devrede: 27/28 istasyon, 88,71 MWp",
            "2 inverter istasyonu bu günden itibaren yeniden devrede sayılıyor.",
        ],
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
                other_figure: {
                    assumption: "no_outage",
                    result: forecast.result,
                },
                assumed_state: {
                    stations_in_service: 27,
                    station_count: 28,
                    panels_mwp: 88.71,
                    since: null,
                    whole_plant: false,
                    stations_back: 2,
                },
            };
        });
        await openPlant(page);
        for (const name of [shown, without])
            await expect(
                page.locator(".day-total").getByText(name, { exact: true }),
            ).toBeVisible();
        for (const line of lines)
            await expect(page.getByText(line, { exact: true })).toBeVisible();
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
        await moment(page, "Start").fill(`${day}T09:00`);
        await page.getByRole("button", { name: "Save", exact: true }).click();
        await expect.poll(() => server.writes.length).toBe(1);
        expect(server.writes[0]!.body).toMatchObject({
            starts_at: `${day}T06:00:00.000Z`,
            ends_at: `${day}T14:00:00.000Z`,
        });
    });

test("the end follows a start ahead and stays where it was entered first", async ({
    page,
}) => {
    await signIn(page);
    await serveOutageWrites(page, answers());
    await openPlant(page, "Outages");
    await report(page);
    const start = moment(page, "Start");
    const end = moment(page, "End day and time");
    await endChoice(page, "given").check();
    // Three in the afternoon: an estimate starts from a whole hour at least one hour away.
    await expect(end).toHaveValue("2026-11-10T16:00");
    await end.fill("2026-11-12T17:00");
    await start.fill("2026-11-12T09:00");
    await expect(end).toHaveValue("2026-11-12T17:00");
    await end.fill("2026-11-12T16:00");
    await start.fill("");
    await expect(end).toHaveValue("2026-11-12T16:00");
    await start.fill("2026-11-13T10:00");
    await expect(end).toHaveValue("2026-11-13T17:00");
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
    await moment(page, "End day and time").fill("2026-11-10T22:00");
    await page.clock.setFixedTime(new Date("2026-11-10T13:02:00Z"));
    await page.getByRole("button", { name: "Save", exact: true }).click();
    await expect(
        page.getByText("Try again to apply your change to the current version"),
    ).toBeVisible();
    await expect(page.locator('input[name="ends_at"]')).toHaveValue(
        "2026-11-10T22:00",
    );
    await page.getByRole("button", { name: "Save", exact: true }).click();
    await expect.poll(() => sent).toHaveLength(2);
    expect(sent[1]!.ends_at).toBe("2026-11-10T19:00:00.000Z");
});

for (const [language, text] of [
    [
        "en",
        {
            section: "Outages",
            plan: "Report outage",
            some: "Some stations",
            first: "Start",
            end: "End day and time",
            wholeDay: "Whole day",
            stations: "Stations out",
            choose: "Choose the stations that are out.",
            station: "Station",
            save: "Save",
            title: "Maintenance",
            card: "11 Nov 2026, 10:00–13:00",
            out: "Stations out: 3, 4, 9",
        },
    ],
    [
        "tr",
        {
            section: "Kesintiler",
            plan: "Kesinti bildir",
            some: "Bazı istasyonlar",
            first: "Başlangıç",
            end: "Bitiş günü ve saati",
            wholeDay: "Tüm gün",
            stations: "Devre dışı istasyonlar",
            choose: "Devre dışı olan istasyonları seçin.",
            station: "İstasyon",
            save: "Kaydet",
            title: "Bakım",
            card: "11 Kasım 2026, 10:00–13:00",
            out: "Devre dışı istasyonlar: 3, 4, 9",
        },
    ],
] as const)
    test(`a job on some stations is entered with exact hours ahead (${language})`, async ({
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
        await expect(first).toHaveValue("2026-11-10T15:00");
        await first.fill("2026-11-11T10:00");
        const end = form.getByLabel(text.end, { exact: true });
        await expect(end).toHaveValue("2026-11-11T11:00");
        await end.fill("2026-11-11T13:00");
        await expect(
            form.getByRole("button", { name: text.wholeDay, exact: true }),
        ).toBeVisible();
        const stations = form.getByRole("group", { name: text.stations });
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
        expect(
            await page.evaluate(
                () =>
                    document.documentElement.scrollWidth <=
                    document.documentElement.clientWidth,
            ),
        ).toBe(true);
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
            starts_at: "2026-11-11T07:00:00.000Z",
            ends_at: "2026-11-11T10:00:00.000Z",
        });
    });

test("whole day button sets midnight to next midnight in one press and stays idempotent", async ({
    page,
}) => {
    await signIn(page, { language: "tr" });
    await countStations(page);
    const server = await serveOutageWrites(page, answers());
    await page.setViewportSize({ width: 390, height: 844 });
    await openPlant(page, "Kesintiler");
    const form = page.getByRole("region", { name: "Kesinti bildir" });
    await page
        .getByRole("button", { name: "Kesinti bildir", exact: true })
        .click();
    await form
        .getByRole("radio", { name: "Bazı istasyonlar", exact: true })
        .check();
    const start = form.getByLabel("Başlangıç", { exact: true });
    await start.fill("2026-11-12T10:00");
    const wholeDay = form.getByRole("button", {
        name: "Tüm gün",
        exact: true,
    });
    await wholeDay.click();
    const end = form.getByLabel("Bitiş günü ve saati", { exact: true });
    await expect(start).toHaveValue("2026-11-12T00:00");
    await expect(end).toHaveValue("2026-11-13T00:00");
    await wholeDay.click();
    await expect(start).toHaveValue("2026-11-12T00:00");
    await expect(end).toHaveValue("2026-11-13T00:00");
    await form
        .getByRole("checkbox", { name: "İstasyon 3", exact: true })
        .check();
    await form.getByRole("button", { name: "Kaydet", exact: true }).click();
    await expect.poll(() => server.writes.length).toBe(1);
    expect(server.writes[0]!.body).toMatchObject({
        effect: "stations_out",
        stations_out: [3],
        starts_at: "2026-11-11T21:00:00.000Z",
        ends_at: "2026-11-12T21:00:00.000Z",
    });
});

test("whole day at 23:30 selects one day even when suggested end lies on tomorrow", async ({
    page,
}) => {
    await page.clock.setFixedTime(new Date("2026-11-10T20:30:00Z")); // 23:30 Istanbul
    await signIn(page, { language: "en" });
    await countStations(page);
    const server = await serveOutageWrites(page, answers());
    await openPlant(page, "Outages");
    await page
        .getByRole("button", { name: "Report outage", exact: true })
        .click();
    await effectChoice(page, "stations_out").check();
    await endChoice(page, "given").check();
    await expect(moment(page, "End day and time")).toHaveValue(
        "2026-11-11T01:00",
    );
    await page.getByRole("button", { name: "Whole day", exact: true }).click();
    await expect(moment(page, "Start")).toHaveValue("2026-11-10T00:00");
    await expect(moment(page, "End day and time")).toHaveValue(
        "2026-11-11T00:00",
    );
    await page
        .getByRole("checkbox", { name: "Station 3", exact: true })
        .check();
    await page.getByRole("button", { name: "Save", exact: true }).click();
    await expect.poll(() => server.writes.length).toBe(1);
    expect(server.writes[0]!.body).toMatchObject({
        starts_at: "2026-11-09T21:00:00.000Z",
        ends_at: "2026-11-10T21:00:00.000Z",
    });
});

test("whole day keeps its end when moving a future start back to midnight today", async ({
    page,
}) => {
    await page.clock.setFixedTime(new Date("2026-11-10T08:00:00Z")); // 11:00 Istanbul
    await signIn(page, { language: "en" });
    await countStations(page);
    const openLoss: typeof activeOutage = {
        ...stationJob,
        status: "active",
        starts_at: "2026-11-10T06:00:00Z", // 09:00 Istanbul
        ends_at: null,
    };
    const server = await serveOutageWrites(page, answers(), [openLoss]);
    await openPlant(page, "Outages");

    // 1. New record: enter today 15:00 (ahead) then press Whole day -> selects Given + tomorrow 00:00.
    await page
        .getByRole("button", { name: "Report outage", exact: true })
        .click();
    await effectChoice(page, "stations_out").check();
    await moment(page, "Start").fill("2026-11-10T15:00");
    await page.getByRole("button", { name: "Whole day", exact: true }).click();
    await expect(endChoice(page, "given")).toBeChecked();
    await expect(moment(page, "Start")).toHaveValue("2026-11-10T00:00");
    await expect(moment(page, "End day and time")).toHaveValue(
        "2026-11-11T00:00",
    );
    await page.getByRole("button", { name: "Close", exact: true }).click();

    // 2. Existing open record (choice "unknown"): move start to 15:00 then press Whole day -> saves with end.
    await page
        .getByRole("button", { name: "Edit outage", exact: true })
        .click();
    await moment(page, "Start").fill("2026-11-10T15:00");
    await page.getByRole("button", { name: "Whole day", exact: true }).click();
    await expect(endChoice(page, "given")).toBeChecked();
    await expect(moment(page, "End day and time")).toHaveValue(
        "2026-11-11T00:00",
    );
    await page.getByRole("button", { name: "Save", exact: true }).click();
    await expect.poll(() => server.writes.length).toBe(1);
    expect(server.writes[0]!.body).toMatchObject({
        starts_at: "2026-11-09T21:00:00.000Z",
        ends_at: "2026-11-10T21:00:00.000Z",
    });
});

test("moving a whole-day job across spring-forward and fall-back DST preserves calendar days", async ({
    page,
}) => {
    await signIn(page, { language: "en" });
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
                paged([
                    { ...region, timezone: "Europe/Sofia", plant: counted },
                ]),
            ),
        }),
    );
    await page.route("**/regions/11/plants/", (route) =>
        route.fulfill({ json: paged([counted]) }),
    );
    await page.clock.setFixedTime(new Date("2026-03-27T10:00:00Z"));
    const sofiaJob: typeof activeOutage = {
        ...stationJob,
        starts_at: "2026-03-27T22:00:00Z", // 2026-03-28 00:00 Sofia
        ends_at: "2026-03-28T22:00:00Z", // 2026-03-29 00:00 Sofia
    };
    const server = await serveOutageWrites(page, answers(), [sofiaJob]);
    await openPlant(page, "Outages");
    await page
        .getByRole("button", { name: "Edit outage", exact: true })
        .click();
    // Spring forward (23h day): 29 Mar 00:00 -> 30 Mar 00:00 (not 01:00).
    await moment(page, "Start").fill("2026-03-29T00:00");
    await expect(moment(page, "End day and time")).toHaveValue(
        "2026-03-30T00:00",
    );
    // Fall back (25h day): 25 Oct 00:00 -> 26 Oct 00:00 (not 23:00).
    await moment(page, "Start").fill("2026-10-25T00:00");
    await expect(moment(page, "End day and time")).toHaveValue(
        "2026-10-26T00:00",
    );
    await page.getByRole("button", { name: "Save", exact: true }).click();
    await expect.poll(() => server.writes.length).toBe(1);
    expect(server.writes[0]!.body).toMatchObject({
        starts_at: "2026-10-24T21:00:00.000Z",
        ends_at: "2026-10-25T22:00:00.000Z",
    });
});

test("an edited partial return in the second repeated hour lets the user pick UTC+2", async ({
    page,
}) => {
    await signIn(page, { language: "en" });
    await page.route("**/api/tenants/1/sites/", (route) =>
        route.fulfill({
            json: answer(
                "PaginatedSiteOutputList",
                paged([{ ...region, timezone: "Europe/Sofia", plant }]),
            ),
        }),
    );
    await page.clock.setFixedTime(new Date("2026-10-25T03:00:00Z")); // 05:00 EET Sofia
    const openLoss: typeof activeOutage = {
        ...stationJob,
        status: "active",
        starts_at: "2026-10-24T12:00:00Z",
        ends_at: null,
        open_loss_question: null,
    };
    const server = await serveOutageWrites(page, answers(), [openLoss]);
    await openPlant(page, "Outages");
    await page
        .getByRole("button", { name: "Back in service", exact: true })
        .click();
    await page
        .getByLabel("Day and time back in service", { exact: true })
        .fill("2026-10-25T03:15");
    const occurrence = page.getByLabel("Repeated hour", { exact: true });
    await expect(occurrence).toBeVisible();
    await occurrence.selectOption({ label: "03:15 (UTC+2)" });
    expect(await accessibilityViolations(page)).toEqual([]);
    await page.getByRole("button", { name: "Save", exact: true }).click();
    await expect.poll(() => server.writes.length).toBe(1);
    expect(server.writes[0]!.body).toMatchObject({
        ends_at: "2026-10-25T01:15:00.000Z",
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
    const end = moment(page, "End day and time");
    await expect(end).toHaveValue("2026-11-13T00:00");
    await wholePlant(page).check();
    await expect(end).toHaveValue("2026-11-13T00:00");
    await page.getByRole("radio", { name: "Some stations" }).check();
    await end.fill("2026-11-12T00:00");
    await page.getByRole("button", { name: "Save", exact: true }).click();
    await expect.poll(() => server.writes.length).toBe(1);
    expect(server.writes[0]!.body).toMatchObject({
        effect: "stations_out",
        stations_out: [3, 4, 9],
        starts_at: "2026-11-10T21:00:00.000Z",
        ends_at: "2026-11-11T21:00:00.000Z",
    });
});

test("a job that has begun ends early by its end time", async ({ page }) => {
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
        page.getByText("9 Nov 2026, 00:00 – 14 Nov 2026, 00:00", {
            exact: true,
        }),
    ).toBeVisible();
    // A job that is over sooner is reported back like any other.
    await expect(
        page.getByRole("button", { name: "Back in service", exact: true }),
    ).toBeVisible();
    await page
        .getByRole("button", { name: "Edit outage", exact: true })
        .click();
    await moment(page, "End day and time").fill("2026-11-10T00:00");
    await page.getByRole("button", { name: "Save", exact: true }).click();
    await expect.poll(() => server.writes.length).toBe(1);
    expect(server.writes[0]!.body).toMatchObject({
        effect: "stations_out",
        starts_at: "2026-11-08T21:00:00.000Z",
        ends_at: "2026-11-09T21:00:00.000Z",
    });
});

test("a job is extended by its end time", async ({ page }) => {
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
    await moment(page, "End day and time").fill("2026-11-13T00:00");
    await page.getByRole("button", { name: "Save", exact: true }).click();
    await expect(
        page.getByText("9 Nov 2026, 00:00 – 13 Nov 2026, 00:00", {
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
        "Counted as in service again since 10 Nov 2026, 00:00. Still out?",
        "Still out",
        "Do not count on an email about this today; tell the person who files the plan.",
    ],
    [
        "tr",
        "Kesintiler",
        "10 Kasım 2026, 00:00 itibarıyla yeniden devrede sayılıyor. Hâlâ devre dışı mı?",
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
            open_loss_stations_back: stationJob.stations_out,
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
                        misses_open_hours: false,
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
                stations: stationJob.stations_out,
            },
        ]);
    });

test("a card asks only about the stations that no later record holds", async ({
    page,
}) => {
    await signIn(page);
    await countStations(page);
    await page.route("**/plants/21/outages/**", (route) =>
        route.fulfill({
            json: answer("IncidentPage", {
                ...paged([
                    {
                        ...stationJob,
                        status: "resolved",
                        starts_at: "2026-10-08T21:00:00Z",
                        ends_at: "2026-10-09T21:00:00Z",
                        open_loss_question: "ran_over",
                        open_loss_stations_back: [3, 9],
                    },
                ]),
                can_propose: false,
                proposal_unavailable_reason: "admin_edits_directly",
            }),
        }),
    );
    await openPlant(page, "Outages");
    await expect(
        page
            .getByRole("article")
            .getByText(
                "Inverter stations 3, 9 count as in service again since 10 Oct 2026, 00:00. Still out?",
                { exact: true },
            ),
    ).toBeVisible();
});

for (const [end, taken] of [
    ["another", true],
    ["another", false],
    ["the stated", true],
] as const)
    test(`${end} end goes to the stations the card names and ${taken ? "asks no more" : "shows what changed meanwhile"}`, async ({
        page,
    }) => {
        await signIn(page);
        await countStations(page);
        const asked = {
            ...stationJob,
            status: "resolved",
            starts_at: "2026-10-08T21:00:00Z",
            ends_at: "2026-10-09T21:00:00Z",
            open_loss_question: "ran_over",
            open_loss_stations_back: [3, 9],
        } satisfies typeof activeOutage;
        const moved = {
            ...asked,
            revision: 2,
            stations_out: [3, 9],
            ends_at: "2026-11-09T09:00:00Z",
            open_loss_question: null,
            open_loss_stations_back: [],
        } satisfies typeof activeOutage;
        const now = taken ? moved : { ...asked, open_loss_stations_back: [4] };
        const sent: { path: string; body: unknown }[] = [];
        await page.route("**/plants/21/outages/**", (route) => {
            const request = route.request();
            if (request.method() === "GET")
                return route.fulfill({
                    json: answer("IncidentPage", {
                        ...paged([sent.length ? now : asked]),
                        can_propose: false,
                        proposal_unavailable_reason: "admin_edits_directly",
                    }),
                });
            sent.push({
                path: new URL(request.url()).pathname,
                body: request.postDataJSON(),
            });
            return taken
                ? route.fulfill({ json: now })
                : route.fulfill({
                      status: 409,
                      json: {
                          code: "incident_revision_changed",
                          message: "Changed",
                          current: now,
                      },
                  });
        });
        await openPlant(page, "Outages");
        const card = page.getByRole("article");
        const question = card.getByText(/count as in service again since/);
        await expect(question).toContainText("Inverter stations 3, 9");

        if (end === "another") {
            await card.getByRole("button", { name: "Change the time" }).click();
            await moment(page, "End day and time").fill("2026-11-09T12:00");
            await card
                .getByRole("button", { name: "Save", exact: true })
                .click();
        } else
            await card.getByRole("button", { name: "No, it is back" }).click();

        await expect(moment(page, "End day and time")).toHaveCount(0);
        if (taken) await expect(question).toHaveCount(0);
        else
            await expect(
                card.getByText(/Inverter station 4 counts as in service again/),
            ).toBeVisible();
        expect(sent).toEqual([
            {
                path: "/api/tenants/1/regions/11/plants/21/outages/51/still-open/",
                body: {
                    expected_revision: 1,
                    question: "ran_over",
                    stations: [3, 9],
                    ends_at:
                        end === "another"
                            ? "2026-11-09T09:00:00.000Z"
                            : asked.ends_at,
                },
            },
        ]);
    });

for (const language of ["en", "tr"] as const) {
    for (const width of [390, 1280]) {
        test(`grid limit records the confirmed export by keyboard (${language}, ${width})`, async ({
            page,
        }) => {
            const tr = language === "tr";
            await signIn(page, { language });
            const server = await serveOutageWrites(page, answers());
            const small = tr && width === 390;
            if (width === 390) {
                const site = {
                    ...plant,
                    display_units: small
                        ? unlicensed800KwUnits
                        : plant.display_units,
                    capacity: {
                        ...plant.capacity,
                        rows: plant.capacity.rows.map((row) => ({
                            ...row,
                            export_limit_mw: null,
                        })),
                    },
                };
                await page.route("**/api/tenants/1/sites/", (route) =>
                    route.fulfill({
                        json: answer(
                            "PaginatedSiteOutputList",
                            paged([{ ...region, plant: site }]),
                        ),
                    }),
                );
                await page.route("**/regions/11/plants/", (route) =>
                    route.fulfill({ json: paged([site]) }),
                );
            }
            await page.setViewportSize({ width, height: 844 });
            await openPlant(page, tr ? "Kesintiler" : "Outages");
            const name = tr ? "Kesinti bildir" : "Report outage";
            await page
                .getByRole("button", { name, exact: true })
                .press("Enter");
            const form = page.getByRole("region", { name });
            await form
                .getByRole("radio", {
                    name: tr ? "Şebeke sınırı" : "Grid limit",
                    exact: true,
                })
                .press("Space");
            const field = form.getByRole("textbox", {
                name: small
                    ? /Şebekeye en fazla.*kW AC/
                    : tr
                      ? /Şebekeye en fazla.*MW AC/
                      : /Maximum export.*MW AC/,
            });
            await expect(field).toHaveValue("");
            const connection = tr
                ? "Kayıtlı bağlantı sınırı"
                : "Recorded connection limit";
            if (width === 390) await expect(form).not.toContainText(connection);
            else await expect(form).toContainText(connection);
            await form
                .getByRole("button", { name: tr ? "Veriş yok" : "No export" })
                .press("Enter");
            await expect(field).toHaveValue("0");
            if (width === 390) await field.fill(tr ? "2,5" : "2.5");
            await form
                .getByLabel(tr ? "Başlangıç" : "Start", { exact: true })
                .fill("2026-11-11T10:00");
            await form
                .getByLabel(tr ? "Bitiş günü ve saati" : "End day and time", {
                    exact: true,
                })
                .fill("2026-11-11T13:00");
            expect(
                await page.evaluate(
                    () =>
                        document.documentElement.scrollWidth <=
                        document.documentElement.clientWidth,
                ),
            ).toBe(true);
            await form
                .getByRole("button", {
                    name: tr ? "Kaydet" : "Save",
                    exact: true,
                })
                .press("Enter");
            await expect.poll(() => server.writes.length).toBe(1);
            expect(server.writes[0]?.body).toMatchObject({
                kind: "grid",
                effect: "grid_limit",
                grid_limit_mw: small ? 0.0025 : width === 390 ? 2.5 : 0,
                available_dc_mw: null,
                stations_out: [],
                starts_at: "2026-11-11T07:00:00.000Z",
                ends_at: "2026-11-11T10:00:00.000Z",
            });
        });
    }
}

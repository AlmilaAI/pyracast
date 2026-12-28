import { expect, test, type Page } from "./support/test";
import { accessibilityViolations } from "./support/accessibility";
import { errorBody } from "./support/errors";
import {
    activeOutage,
    answers,
    now,
    openPlant,
    serveOutageWrites,
    signIn,
    effectChoice,
    endChoice,
    writeTitle,
} from "./support/plant-screens";
import {
    answer,
    paged,
    plant,
    region,
    unlicensed800KwUnits,
} from "./support/workspace";
import type { ErrorBody } from "../src/lib/api/errors";
import type { components } from "../src/lib/schema";

test.use({
    timezoneId: "Europe/Istanbul",
    viewport: { width: 390, height: 844 },
});

type Schemas = components["schemas"];
type CapacityRow = Partial<Schemas["CapacityRowOutput"]>;

const uncounted = {
    inverter_station_count: null,
    inverter_capacity_mw: null,
} satisfies CapacityRow;
const counted = {
    inverter_station_count: 12,
    inverter_capacity_mw: 4,
} satisfies CapacityRow;

// Stations 4 and 10 went out on 9 November, station 7 four days earlier.
const stationsOut: (typeof activeOutage)[] = [
    {
        ...activeOutage,
        id: 52,
        title: "Fan",
        effect: "stations_out",
        stations_out: [4, 10],
        starts_at: "2026-11-08T21:00:00Z",
    },
    {
        ...activeOutage,
        id: 51,
        title: "Transformer",
        effect: "stations_out",
        stations_out: [7],
        starts_at: "2026-11-04T21:00:00Z",
    },
];

test.beforeEach(({ page }) => page.clock.setFixedTime(now));

async function servePlant(
    page: Page,
    first: CapacityRow[],
    units: Schemas["DisplayUnitsOutput"] = plant.display_units,
) {
    let rows = first;
    const served = () => ({
        ...plant,
        display_units: units,
        capacity: {
            ...plant.capacity,
            rows: rows.map((row, index) => ({
                ...plant.capacity.rows[0]!,
                entry: rows.length - index,
                ...row,
            })),
        },
    });
    await page.route("**/api/tenants/1/sites/", (route) =>
        route.fulfill({
            json: answer(
                "PaginatedSiteOutputList",
                paged([
                    { ...region, plant: served() as unknown as typeof plant },
                ]),
            ),
        }),
    );
    await page.route("**/regions/11/plants/", (route) =>
        route.fulfill({ json: paged([served()]) }),
    );
    return {
        change(next: CapacityRow[]) {
            rows = next;
        },
    };
}

async function refuseOnce(page: Page, status: number, json: ErrorBody) {
    let refused = false;
    await page.route("**/plants/21/outages/", (route) => {
        if (refused || route.request().method() === "GET")
            return route.fallback();
        refused = true;
        return route.fulfill({ status, json });
    });
}

async function reportOutage(
    page: Page,
    effect: "stations_out" | "reduced_capacity" | "plant_stopped",
) {
    await page
        .getByRole("button", { name: /^(Report outage|Kesinti bildir)$/ })
        .click();
    await effectChoice(page, effect).check();
    await endChoice(page, "unknown").check();
}

const station = (page: Page, name: string) =>
    page.getByRole("checkbox", { name, exact: true });

test("an administrator says how many stations there are inside the outage form", async ({
    page,
}) => {
    await signIn(page, { language: "tr" });
    const served = await servePlant(page, [uncounted]);
    const server = await serveOutageWrites(page, answers());
    await openPlant(page, "Kesintiler");
    await reportOutage(page, "stations_out");
    const count = page.getByLabel("Kaç inverter istasyonu var?");
    await expect(count).toHaveValue("");
    await expect(page.getByRole("checkbox")).toHaveCount(0);
    await count.fill("12");
    await expect(
        page.getByRole("checkbox", { name: /^İstasyon \d+$/ }),
    ).toHaveCount(12);
    await station(page, "İstasyon 3").check();
    await page
        .getByLabel(
            "İnverterlerin toplam gücü (MW AC), bilmiyorsanız boş bırakın",
        )
        .fill("4,2");
    expect(await accessibilityViolations(page)).toEqual([]);
    expect(
        await page.evaluate(
            () =>
                document.documentElement.scrollWidth <=
                document.documentElement.clientWidth,
        ),
    ).toBe(true);
    served.change([counted]);
    await page.getByRole("button", { name: "Kaydet", exact: true }).click();
    await expect(
        page.getByText("Devre dışı istasyonlar: 3", { exact: true }),
    ).toBeVisible();
    expect(server.writes).toHaveLength(1);
    expect(server.writes[0]!.body).toMatchObject({
        effect: "stations_out",
        stations_out: [3],
        stations: { inverter_station_count: 12, inverter_capacity_mw: 4.2 },
    });

    await reportOutage(page, "stations_out");
    await expect(station(page, "İstasyon 12")).toBeVisible();
    await expect(count).toHaveCount(0);
});

test("a refused save keeps the number, the power and the chosen station", async ({
    page,
}) => {
    await signIn(page);
    await servePlant(page, [uncounted], unlicensed800KwUnits);
    const server = await serveOutageWrites(page, answers());
    await openPlant(page, "Outages");
    await reportOutage(page, "stations_out");
    const count = page.getByLabel("How many inverter stations are there?");
    const power = page.getByLabel(/^Total inverter power \(kW AC\)/);
    const save = page.getByRole("button", { name: "Save", exact: true });
    await count.fill("101");
    await save.click();
    await expect(
        page
            .getByRole("alert")
            .filter({ hasText: "Enter a whole number from 1 to 100." }),
    ).toBeVisible();
    await count.fill("4");
    await station(page, "Station 2").check();
    await power.fill("0");
    await save.click();
    await expect(
        page
            .getByRole("alert")
            .filter({ hasText: "Enter an inverter capacity as a number." }),
    ).toBeVisible();
    expect(server.writes).toHaveLength(0);

    await power.fill("700");
    const refusal = "Enter the total of all inverters.";
    await refuseOnce(
        page,
        400,
        errorBody("invalid_request", refusal, {
            fields: { inverter_capacity_mw: refusal },
        }),
    );
    await save.click();
    await expect(
        page.getByRole("alert").filter({ hasText: refusal }),
    ).toBeVisible();
    await expect(count).toHaveValue("4");
    await expect(power).toHaveValue("700");
    await expect(station(page, "Station 2")).toBeChecked();
    await power.fill("");
    await save.click();
    await expect(
        page.getByText("Stations out: 2", { exact: true }),
    ).toBeVisible();
    expect(server.writes[0]!.body).toMatchObject({
        stations: { inverter_station_count: 4, inverter_capacity_mw: null },
    });
});

test("a number a colleague entered meanwhile replaces the question and keeps the chosen station", async ({
    page,
}) => {
    await signIn(page);
    const served = await servePlant(page, [uncounted]);
    await serveOutageWrites(page, answers());
    await openPlant(page, "Outages");
    await reportOutage(page, "stations_out");
    const count = page.getByLabel("How many inverter stations are there?");
    await count.fill("10");
    await station(page, "Station 3").check();
    await refuseOnce(
        page,
        409,
        errorBody(
            "capacity_entry_changed",
            "This change was edited while you were editing.",
        ),
    );
    served.change([counted]);
    await page.getByRole("button", { name: "Save", exact: true }).click();
    await expect(count).toHaveCount(0);
    await expect(station(page, "Station 12")).toBeVisible();
    await expect(station(page, "Station 3")).toBeChecked();
});

test("a job whose answer was lost is saved once although the plant holds the number by then", async ({
    page,
}) => {
    await signIn(page);
    const served = await servePlant(page, [uncounted]);
    const server = await serveOutageWrites(page, answers("abort"));
    await openPlant(page, "Outages");
    await reportOutage(page, "stations_out");
    await page.getByLabel("Start", { exact: true }).fill("2026-11-12T10:00");
    const count = page.getByLabel("How many inverter stations are there?");
    await count.fill("12");
    await station(page, "Station 5").check();
    served.change([counted]);
    const save = page.getByRole("button", { name: "Save", exact: true });
    await save.click();
    await expect(
        page
            .getByRole("alert")
            .filter({ hasText: "It is not known whether it was saved." }),
    ).toBeVisible();
    await expect(count).toHaveCount(0);
    await expect(station(page, "Station 5")).toBeChecked();
    await save.click();
    await expect(save).toHaveCount(0);
    expect(server.writes).toHaveLength(2);
    expect(server.writes[1]!.body.idempotency_key).toBe(
        server.writes[0]!.body.idempotency_key,
    );
    await expect(page.locator("h3[data-outage]")).toHaveCount(1);
});

test("a number a colleague entered meanwhile replaces the question on a found stop too", async ({
    page,
}) => {
    await signIn(page);
    const served = await servePlant(page, [uncounted]);
    await serveOutageWrites(page, answers());
    let row: Schemas["OutageCandidate"] = {
        id: 2,
        revision: 1,
        kind: "full_stop",
        status: "ongoing",
        review_status: "pending",
        priority: "red",
        starts_at: "2026-11-08T07:00:00Z",
        ends_at: null,
        observed_through: "2026-11-09T12:00:00Z",
        actual_mwh: 0,
        expected_mwh: 2.2,
        severity: 1,
        evidence_start: "2026-11-08T07:00:00Z",
        evidence_end: "2026-11-09T12:00:00Z",
        incident_id: null,
        reviewed_at: null,
        decision_reason: "",
    };
    await page.route("**/plants/21/outage-candidates/", (route) =>
        route.fulfill({ json: answer("OutageCandidatePage", paged([row])) }),
    );
    const sent: Schemas["OutageCandidateConfirm"][] = [];
    await page.route("**/plants/21/outage-candidates/2/confirm/", (route) => {
        sent.push(route.request().postDataJSON());
        if (sent.length === 1)
            return route.fulfill({
                status: 409,
                json: errorBody(
                    "capacity_entry_changed",
                    "This change was edited while you were editing.",
                ),
            });
        row = {
            ...row,
            revision: 2,
            review_status: "confirmed",
            incident_id: activeOutage.id,
            reviewed_at: now.toISOString(),
        };
        return route.fulfill({ json: answer("OutageCandidate", row) });
    });
    await openPlant(page, "Outages");
    await page
        .getByRole("button", { name: "Record as outage", exact: true })
        .click();
    const form = page.getByRole("region", { name: "Record as outage" });
    await effectChoice(form, "stations_out").check();
    await endChoice(form, "unknown").check();
    const count = form.getByLabel("How many inverter stations are there?");
    await count.fill("10");
    await station(page, "Station 3").check();
    served.change([counted]);
    const save = form.getByRole("button", { name: "Save", exact: true });
    await save.click();
    await expect(count).toHaveCount(0);
    await expect(station(page, "Station 12")).toBeVisible();
    await expect(station(page, "Station 3")).toBeChecked();
    await save.click();
    await expect(page.getByText("Outage recorded.")).toBeVisible();
    expect(sent[0]!.stations?.inverter_station_count).toBe(10);
    expect(sent[1]!.stations).toBeUndefined();
    expect(sent[1]!.stations_out).toEqual([3]);
});

test("the number of another period is offered with its day", async ({
    page,
}) => {
    await signIn(page);
    await servePlant(page, [
        { ...counted, first_day: "2026-11-08" },
        { ...uncounted, first_day: "2026-01-01" },
    ]);
    await serveOutageWrites(page, answers());
    await openPlant(page, "Outages");
    await reportOutage(page, "stations_out");
    const count = page.getByLabel("How many inverter stations are there?");
    await expect(count).toHaveCount(0);
    await page.getByLabel("Start", { exact: true }).fill("2026-11-03T00:00");
    await expect(count).toHaveValue("12");
    await expect(
        page.getByText(/^Taken from the record of 8 November 2026\./),
    ).toBeVisible();
    await expect(station(page, "Station 12")).toBeVisible();
});

test("a member reads what can be reported today and keeps what was typed", async ({
    page,
}) => {
    await signIn(page, { role: "viewer" });
    await servePlant(page, [uncounted]);
    await serveOutageWrites(page, answers(), [], { member: true });
    await openPlant(page, "Outages");
    await reportOutage(page, "stations_out");
    await writeTitle(page, "Fan of station 4");
    await page.getByLabel("Start", { exact: true }).fill("2026-11-08T00:00");
    await expect(
        page.getByText(
            "You can choose stations once the workspace administrator enters how many there are. To report it now, choose “Some of the panels”.",
            { exact: true },
        ),
    ).toBeVisible();
    await expect(
        page.getByLabel("How many inverter stations are there?"),
    ).toHaveCount(0);
    await effectChoice(page, "reduced_capacity").check();
    await expect(page.getByLabel("Title")).toHaveValue("Fan of station 4");
    await expect(page.getByLabel("Start", { exact: true })).toHaveValue(
        "2026-11-08T00:00",
    );
});

test("stations of an open record are marked and not chosen again", async ({
    page,
}) => {
    await signIn(page, { language: "tr" });
    await servePlant(page, [counted]);
    await serveOutageWrites(page, answers(), stationsOut);
    await openPlant(page, "Kesintiler");
    await reportOutage(page, "stations_out");
    await expect(
        page.getByText(
            "Zaten devre dışı: 4, 10 (9 Kasım 2026 tarihinden beri)",
            {
                exact: true,
            },
        ),
    ).toBeVisible();
    await expect(
        page.getByText("Zaten devre dışı: 7 (5 Kasım 2026 tarihinden beri)", {
            exact: true,
        }),
    ).toBeVisible();
    const seventh = station(
        page,
        "İstasyon 7, 5 Kasım 2026 tarihinden beri devre dışı",
    );
    await expect(seventh).toBeDisabled();
    await expect(station(page, "İstasyon 5")).toBeEnabled();
    expect(await accessibilityViolations(page)).toEqual([]);

    // An earlier fault that was over before the open record began is another fact.
    await page
        .getByLabel("Başlangıç", { exact: true })
        .fill("2026-11-01T00:00");
    await endChoice(page, "given").check();
    const last = page.getByLabel("Bitiş günü ve saati", { exact: true });
    await last.fill("2026-11-03T00:00");
    await seventh.check();
    await last.fill("2026-11-06T00:00");
    await expect(seventh).toBeDisabled();
    await expect(seventh).not.toBeChecked();
});

test("a record is edited without marks on its own stations", async ({
    page,
}) => {
    await signIn(page);
    await servePlant(page, [counted]);
    await serveOutageWrites(page, answers(), stationsOut);
    await openPlant(page, "Outages");
    await page
        .getByRole("article")
        .filter({ hasText: "Transformer" })
        .getByRole("button", { name: "Edit outage", exact: true })
        .click();
    await expect(station(page, "Station 7")).toBeChecked();
    await expect(
        station(page, "Station 4, out since 9 Nov 2026"),
    ).toBeDisabled();
});

test("a job is planned on a station that is out, and asks for the number where it is missing", async ({
    page,
}) => {
    await signIn(page);
    const served = await servePlant(page, [counted]);
    const server = await serveOutageWrites(page, answers(), stationsOut);
    await openPlant(page, "Outages");
    const planStations = async () => {
        await page
            .getByRole("button", { name: "Report outage", exact: true })
            .click();
        await effectChoice(page, "stations_out").check();
        await page
            .getByLabel("Start", { exact: true })
            .fill("2026-11-12T10:00");
    };
    await planStations();
    await station(page, "Station 4, out since 9 Nov 2026").check();
    await page.getByRole("button", { name: "Save", exact: true }).click();
    await expect.poll(() => server.writes.length).toBe(1);
    expect(server.writes[0]!.body.stations_out).toEqual([4]);

    served.change([uncounted]);
    await page.reload();
    await planStations();
    await page.getByLabel("How many inverter stations are there?").fill("12");
    await station(page, "Station 5").check();
    await page.getByRole("button", { name: "Save", exact: true }).click();
    await expect.poll(() => server.writes.length).toBe(2);
    expect(server.writes[1]!.body).toMatchObject({
        stations_out: [5],
        stations: { inverter_station_count: 12, inverter_capacity_mw: null },
    });
});

test("a report whose answer was lost keeps its stations and is sent again as it was", async ({
    page,
}) => {
    await signIn(page, { language: "tr" });
    await servePlant(page, [counted]);
    const server = await serveOutageWrites(page, answers("abort"));
    await openPlant(page, "Kesintiler");
    await reportOutage(page, "stations_out");
    const second = page.getByRole("checkbox", { name: /^İstasyon 2(,|$)/ });
    await second.check();
    await endChoice(page, "unknown").check();
    const save = page.getByRole("button", { name: "Kaydet", exact: true });
    await save.click();

    await expect(page.getByText(/^Zaten devre dışı: 2 /)).toBeVisible();
    await expect(second).toBeChecked();
    await save.click();
    await expect(save).toHaveCount(0);
    expect(server.writes).toHaveLength(2);
    expect(server.writes[1]).toEqual(server.writes[0]);
    await expect(page.getByRole("article")).toHaveCount(1);
});

test("a second full stop names the record that stands and opens it", async ({
    page,
}) => {
    await signIn(page, { language: "tr" });
    await serveOutageWrites(page, answers(), [
        { ...activeOutage, starts_at: "2026-11-10T06:40:00Z" },
    ]);
    await openPlant(page, "Kesintiler");
    await reportOutage(page, "plant_stopped");
    const notice = page.getByText(
        /^Santral zaten duruyor olarak kayıtlı \(başlangıç: .*09:40\)\./,
    );
    await expect(notice).toBeVisible();

    // A stop that was over before it began is another stop.
    await page
        .getByLabel("Başlangıç", { exact: true })
        .fill("2026-11-09T09:00");
    await endChoice(page, "given").check();
    await page
        .getByLabel("Bitiş günü ve saati", { exact: true })
        .fill("2026-11-09T11:00");
    await expect(notice).toHaveCount(0);
    await endChoice(page, "unknown").check();
    await page.getByRole("button", { name: "Kaydı aç", exact: true }).click();
    await expect(
        page.getByRole("heading", {
            name: "Inverter disconnected",
            exact: true,
        }),
    ).toBeFocused();
    await expect(effectChoice(page, "plant_stopped")).toHaveCount(0);
});

test("a stop a colleague recorded meanwhile is named after the refusal", async ({
    page,
}) => {
    await signIn(page);
    const stops: (typeof activeOutage)[] = [];
    await page.route("**/plants/21/outages/", (route) => {
        if (route.request().method() === "GET")
            return route.fulfill({
                json: answer("IncidentPage", {
                    ...paged(stops),
                    can_propose: false,
                    proposal_unavailable_reason: "admin_edits_directly",
                }),
            });
        stops.push(activeOutage);
        const refusal = "The plant is already recorded as stopped.";
        return route.fulfill({
            status: 400,
            json: errorBody("incident_overlap", refusal, {
                fields: { starts_at: refusal },
            }),
        });
    });
    await openPlant(page, "Outages");
    await reportOutage(page, "plant_stopped");
    await page.getByLabel("Start", { exact: true }).fill("2026-11-10T09:00");

    await page
        .getByLabel("Reason", { exact: true })
        .selectOption({ label: "Grid" });
    const record = page.getByRole("button", { name: "Open the record" });
    await expect(record).toHaveCount(0);
    await page.getByRole("button", { name: "Save", exact: true }).click();
    await expect(record).toBeVisible();
});

test("total inverter power is asked once when station count is already set, with a blank path on", async ({
    page,
}) => {
    await signIn(page, { language: "tr" });
    const countedWithoutAc: CapacityRow = {
        inverter_station_count: 20,
        inverter_capacity_mw: null,
        dc_capacity_mw: 60,
        export_limit_mw: 50,
    };
    const served = await servePlant(page, [countedWithoutAc]);
    const server = await serveOutageWrites(page, answers());
    await openPlant(page, "Kesintiler");
    await reportOutage(page, "stations_out");

    const power = page.getByLabel(
        "İnverterlerin toplam gücü (MW AC), bilmiyorsanız boş bırakın",
    );
    await expect(power).toBeVisible();
    await expect(
        page.getByText(
            "Tahmin bu gücü aşmaz, arızada buna göre düşer. Tüm inverterlerin AC toplamı; tek hat şemasında yazar.",
            { exact: true },
        ),
    ).toBeVisible();
    await expect(page.getByLabel("Kaç inverter istasyonu var?")).toHaveCount(0);

    // Leaving inverter power blank submits cleanly without modifying capacity.
    await station(page, "İstasyon 2").check();
    await page.getByRole("button", { name: "Kaydet", exact: true }).click();
    await expect.poll(() => server.writes.length).toBe(1);
    expect(server.writes[0]!.body).not.toHaveProperty("stations");

    // Entering inverter power saves it alongside the outage, after which it is not asked again.
    await reportOutage(page, "stations_out");
    await power.fill("52");
    await station(page, "İstasyon 3").check();
    served.change([{ ...countedWithoutAc, inverter_capacity_mw: 52 }]);
    await page.getByRole("button", { name: "Kaydet", exact: true }).click();
    await expect.poll(() => server.writes.length).toBe(2);
    expect(server.writes[1]!.body).toMatchObject({
        stations: {
            inverter_station_count: 20,
            inverter_capacity_mw: 52,
        },
    });

    await reportOutage(page, "stations_out");
    await expect(power).toHaveCount(0);
    expect(await accessibilityViolations(page)).toEqual([]);
});

test("panel power left shows in-service power now and persistence note while other losses are open", async ({
    page,
}) => {
    await signIn(page, { language: "tr" });
    await servePlant(page, [
        {
            inverter_station_count: 20,
            inverter_capacity_mw: 50,
            dc_capacity_mw: 60,
            export_limit_mw: 50,
        },
    ]);
    await page.route("**/plants/21/outages/", (route) =>
        route.fulfill({
            json: answer("IncidentPage", {
                ...paged([
                    {
                        ...activeOutage,
                        id: 61,
                        title: "İstasyon arızası",
                        effect: "stations_out",
                        stations_out: [4, 5, 6, 7],
                        starts_at: "2026-11-08T21:00:00Z",
                    },
                    {
                        ...activeOutage,
                        id: 62,
                        title: "Dizi arızası",
                        effect: "reduced_capacity",
                        available_dc_mw: 45,
                        starts_at: "2026-11-09T21:00:00Z",
                    },
                ]),
                can_propose: false,
                proposal_unavailable_reason: "admin_edits_directly",
                in_service_dc_mw: 45,
                other_in_service_dc_mw: { "61": null, "62": 48 },
            }),
        }),
    );
    await openPlant(page, "Kesintiler");
    await reportOutage(page, "reduced_capacity");

    await expect(
        page.getByText("Kurulu: 60 MWp · Şu an devrede: 45\u00a0MWp", {
            exact: true,
        }),
    ).toBeVisible();
    await expect(
        page.getByText(
            "Tüm arızalardan sonra kalan toplamı girin. Bu sınır, diğer kesintiler bitse bile bu kayıt sonlanana kadar geçerli kalır.",
            { exact: true },
        ),
    ).toBeVisible();

    // An outage that is over returns to the plain installed ceiling.
    await page
        .getByLabel("Başlangıç", { exact: true })
        .fill("2026-11-09T09:00");
    await endChoice(page, "given").check();
    await page
        .getByLabel("Bitiş günü ve saati", { exact: true })
        .fill("2026-11-09T14:00");
    await expect(
        page.getByText("Kurulu: 60 MWp", { exact: true }),
    ).toBeVisible();

    // Editing an existing panel outage shows what OTHER losses leave in service (48 MWp, not its own 45 MWp).
    await page.getByRole("button", { name: "Vazgeç", exact: true }).click();
    await page
        .getByRole("article")
        .filter({ hasText: "Dizi arızası" })
        .getByRole("button", { name: "Kesintiyi düzenle", exact: true })
        .click();
    await expect(
        page.getByText("Kurulu: 60 MWp · Şu an devrede: 48\u00a0MWp", {
            exact: true,
        }),
    ).toBeVisible();
    expect(await accessibilityViolations(page)).toEqual([]);
});

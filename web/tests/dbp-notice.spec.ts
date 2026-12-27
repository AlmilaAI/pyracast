import type { Page } from "@playwright/test";
import type { components } from "@/lib/schema";
import { accessibilityViolations } from "./support/accessibility";
import { plantPath } from "./support/forecast-series";
import { activeOutage } from "./support/plant-screens";
import { expect, test } from "./support/test";
import {
    accountWith,
    answer,
    mockApi,
    paged,
    sessionIdentity,
    tenantRow,
} from "./support/workspace";

type Schemas = components["schemas"];

const SAVE_TIME = "2027-01-05T07:20:00Z"; // 10:20 Istanbul
const START_TIME = "2027-01-05T07:15:00Z"; // 10:15 Istanbul

function lossRow(
    start: string,
    end: string | null,
    {
        available,
        out,
        byDay = false,
    }: { available: number | null; out: number | null; byDay?: boolean },
) {
    return {
        starts_at: start,
        ends_at: end,
        starts_by_day: byDay,
        ends_by_day: byDay && end !== null,
        available_mw: available,
        unavailable_mw: out,
    };
}

async function setupOutages(
    page: Page,
    {
        language = "tr",
        rows = [],
        onCreate,
    }: {
        language?: "tr" | "en";
        rows?: Schemas["IncidentListOutput"][];
        onCreate?: () => Schemas["IncidentListOutput"];
    } = {},
) {
    await page.setViewportSize({ width: 390, height: 844 });
    await page.clock.setFixedTime(new Date(SAVE_TIME));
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
                tenantRow({ id: 1, name: "Sunfield Energy", role: "admin" }),
            ]),
        }),
    );
    const listRows = [...rows];
    await page.route("**/api/**/plants/*/outages/", (route) => {
        if (route.request().method() === "GET") {
            return route.fulfill({
                json: answer("IncidentPage", {
                    ...paged(listRows),
                    can_propose: false,
                    proposal_unavailable_reason: "admin_edits_directly",
                }),
            });
        }
        if (route.request().method() === "POST" && onCreate) {
            const createdRow = onCreate();
            listRows.unshift(createdRow);
            return route.fulfill({
                status: 201,
                json: {
                    ...activeOutage,
                    id: createdRow.id,
                    revision: createdRow.revision,
                    kind: createdRow.kind,
                    effect: createdRow.effect,
                    title: createdRow.title,
                    notes: createdRow.notes,
                    starts_at: createdRow.starts_at,
                    ends_at: createdRow.ends_at,
                    expected_return_on: createdRow.expected_return_on,
                    created_at: createdRow.created_at,
                    updated_at: createdRow.updated_at,
                },
            });
        }
        return route.fallback();
    });
}

test("Turkish card shows quiet DBP note after save, unfolds fields in DBP order without guessing midnight, and copies", async ({
    page,
}) => {
    const savedRow: Schemas["IncidentListOutput"] = {
        ...activeOutage,
        id: 77,
        revision: 1,
        kind: "inverter",
        effect: "plant_stopped",
        title: "Ana kesici açtı",
        notes: "",
        starts_at: START_TIME,
        ends_at: null,
        expected_return_on: "2027-01-07",
        created_at: SAVE_TIME,
        updated_at: SAVE_TIME,
        pending_request_id: null,
        pending_return_request_id: null,
        open_loss_question: null,
        open_loss_next_ask_on: null,
        open_loss_answer_id: null,
        open_loss_recorded_by: null,
        open_loss_confirmed_on: null,
        dbp_notice: {
            certainty: "required",
            filer: "plant",
            facility: "ORNEK GES",
            eic: "40W000005013701Q",
            uevcb: "40W000005013702O",
            planned: false,
            overlaps: false,
            rows: [lossRow(START_TIME, null, { available: 0, out: 40 })],
            return_on: "2027-01-07",
        },
    };

    await page.addInitScript(() => {
        let copied = "";
        Object.defineProperty(navigator, "clipboard", {
            configurable: true,
            value: {
                writeText: (text: string) => {
                    copied = text;
                    return Promise.resolve();
                },
                readText: () => Promise.resolve(copied),
            },
        });
    });

    await setupOutages(page, { language: "tr", onCreate: () => savedRow });
    await page.goto(`${plantPath}/outages/`);

    await page
        .getByRole("button", { name: "Kesinti bildir", exact: true })
        .click();
    await page
        .locator("form select[name=effect]")
        .selectOption("plant_stopped");
    await page.locator('form [name="stands_tomorrow"][value="yes"]').check();
    await page.locator("form select[name=kind]").selectOption("inverter");
    await page.locator("form input[name=title]").fill("Ana kesici açtı");
    await page.locator("form button[type=submit]").click();

    const note = page.locator('[data-dbp-notice="card"]');
    await expect(note).toBeVisible();
    await expect(note).toContainText("Bu kesintide yaklaşık 40 MW devre dışı.");
    await expect(note).toContainText(
        "gecikmeksizin, ortaya çıktığı andan itibaren en geç 1 saat içinde",
    );
    await expect(note).toContainText("Pyracast bu girişi yapmaz.");
    await expect(
        note.getByRole("link", { name: "DBP duyurusunu aç" }),
    ).toHaveAttribute("target", "_blank");
    await expect(note).toContainText("Canlı açılış 1 Ocak 2027.");

    // Folded by default; unfolding reveals exact DBP field order and no guessed midnight.
    await note.locator("summary").click();
    await expect(note.locator("dt")).toHaveText([
        "Santral/Tesis",
        "Santral/Tesis EIC Kodu",
        "UEVÇB EIC Kodu",
        "Planlı/Plansız",
        "Arıza/Bakım",
        "Olay Durumu",
        "Başlangıç Tarihi",
        "Bitiş Tarihi",
        "Kullanılabilir Kapasite",
        "Kullanılmayan Kapasite",
        "Açıklama",
    ]);
    await expect(note).toContainText("05/01/2027 10:15:00");
    await expect(note).toContainText(
        "07/01/2027 — tahmini bitiş saatini DBP'de girin",
    );
    await expect(note).not.toContainText("00:00:00");

    await note.getByRole("button", { name: "Alanları kopyala" }).click();
    await expect(
        note.getByRole("button", { name: "Kopyalandı" }),
    ).toBeVisible();
    const copied = await page.evaluate(() => navigator.clipboard.readText());
    expect(copied).toContain("Santral/Tesis: ORNEK GES");
    expect(copied).toContain("Kullanılmayan Kapasite: 40 MW");

    const overflow = await page.evaluate(
        () => document.documentElement.scrollWidth - window.innerWidth,
    );
    expect(overflow).toBeLessThanOrEqual(0);
    expect(await accessibilityViolations(page)).toEqual([]);
});

test("English aggregator and possible cards show plain wording and omit midnight for partial outages", async ({
    page,
}) => {
    const base = {
        ...activeOutage,
        revision: 1,
        created_at: SAVE_TIME,
        updated_at: SAVE_TIME,
        pending_request_id: null,
        pending_return_request_id: null,
        open_loss_question: null,
        open_loss_next_ask_on: null,
        open_loss_answer_id: null,
        open_loss_recorded_by: null,
        open_loss_confirmed_on: null,
    };
    const aggRow: Schemas["IncidentListOutput"] = {
        ...base,
        id: 81,
        kind: "maintenance",
        effect: "stations_out",
        stations_out: [1, 2, 3],
        title: "Planned inverter work",
        notes: "",
        planned: true,
        starts_at: "2027-01-05T21:00:00Z", // 2027-01-06 00:00 Istanbul
        ends_at: "2027-01-06T21:00:00Z", // 2027-01-07 00:00 Istanbul
        dbp_notice: {
            certainty: "required",
            filer: "aggregator",
            facility: "STEPPE GES",
            eic: null,
            uevcb: null,
            planned: true,
            overlaps: false,
            rows: [
                lossRow("2027-01-05T21:00:00Z", "2027-01-06T21:00:00Z", {
                    available: 15,
                    out: 30,
                    byDay: true,
                }),
            ],
            return_on: null,
        },
    };
    const possibleRow: Schemas["IncidentListOutput"] = {
        ...base,
        id: 82,
        kind: "other",
        effect: "unknown",
        title: "Grid voltage drop",
        notes: "",
        starts_at: START_TIME,
        ends_at: null,
        dbp_notice: {
            certainty: "possible",
            filer: "plant",
            facility: "STEPPE GES",
            eic: null,
            uevcb: null,
            planned: false,
            overlaps: false,
            rows: [lossRow(START_TIME, null, { available: null, out: null })],
            return_on: null,
        },
    };

    await setupOutages(page, { language: "en", rows: [aggRow, possibleRow] });
    await page.goto(`${plantPath}/outages/`);

    const cards = page.locator('[data-dbp-notice="card"]');
    await expect(cards).toHaveCount(2);

    // Aggregator card: notifies aggregator, omits announcement link, no 00:00:00 midnight.
    await expect(cards.nth(0)).toContainText(
        "About 30 MW is out in this outage.",
    );
    await expect(cards.nth(0)).toContainText(
        "Tell your aggregator immediately; they file the plan",
    );
    await expect(cards.nth(0).getByRole("link")).toHaveCount(0);
    await cards.nth(0).locator("summary").click();
    await expect(cards.nth(0)).toContainText("06/01/2027 — enter hour on DBP");
    await expect(cards.nth(0)).not.toContainText("00:00:00");

    // Possible card: plain conditional sentence + announcement link.
    await expect(cards.nth(1)).toContainText(
        "If this is a licensed plant losing 30 MW or more",
    );
    await expect(
        cards.nth(1).getByRole("link", { name: "Open DBP announcement" }),
    ).toBeVisible();
});

test("a running fault is copied as unplanned with its loss row by row", async ({
    page,
}) => {
    const row: Schemas["IncidentListOutput"] = {
        ...activeOutage,
        id: 90,
        revision: 1,
        kind: "inverter",
        effect: "plant_stopped",
        title: "Trafo arızası",
        planned: true,
        starts_at: "2027-01-05T04:00:00Z",
        ends_at: "2027-01-05T17:00:00Z",
        created_at: SAVE_TIME,
        updated_at: SAVE_TIME,
        pending_request_id: null,
        pending_return_request_id: null,
        open_loss_question: null,
        open_loss_next_ask_on: null,
        open_loss_answer_id: null,
        open_loss_recorded_by: null,
        open_loss_confirmed_on: null,
        dbp_notice: {
            certainty: "required",
            filer: "plant",
            facility: "ORNEK GES",
            eic: null,
            uevcb: null,
            planned: false,
            overlaps: true,
            rows: [
                lossRow("2027-01-05T04:00:00Z", "2027-01-05T09:00:00Z", {
                    available: 10,
                    out: 30,
                }),
                lossRow("2027-01-05T09:00:00Z", "2027-01-05T17:00:00Z", {
                    available: 0,
                    out: 40,
                }),
            ],
            return_on: null,
        },
    };
    await setupOutages(page, { rows: [row] });
    await page.goto(`${plantPath}/outages/`);

    const note = page.locator('[data-dbp-notice="card"]');
    await expect(note).toContainText(
        "Çakışan kesintilerle birlikte en fazla 40 MW devre dışı.",
    );
    await expect(note).toContainText(
        "aynı saatleri diğer kesintinin kartından yeniden girmeyin",
    );
    await note.locator("summary").click();
    await expect(note.locator("dd")).toHaveText([
        "ORNEK GES",
        "DBP'de girin",
        "DBP'de girin",
        "Plansız",
        "Arıza",
        "Aktif",
        "05/01/2027 07:00:00",
        "05/01/2027 12:00:00",
        "10 MW",
        "30 MW",
        "05/01/2027 12:00:00",
        "05/01/2027 20:00:00",
        "0 MW",
        "40 MW",
        "Trafo arızası",
    ]);
    expect(
        await page.evaluate(
            () => document.documentElement.scrollWidth - window.innerWidth,
        ),
    ).toBeLessThanOrEqual(0);
    expect(await accessibilityViolations(page)).toEqual([]);
});

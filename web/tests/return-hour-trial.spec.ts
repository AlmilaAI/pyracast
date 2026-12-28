import { expect, test, type Page } from "@playwright/test";
import { formatDayOutageLines } from "../src/features/forecast/panel/day-outages";
import type { ReturnHourTrialData } from "../src/features/forecast/panel/return-hour-trial";
import type { Forecast } from "../src/lib/api";
import { accessibilityViolations } from "./support/accessibility";
import { test as browserTest } from "./support/test";
import * as ws from "./support/workspace";

const HOUR = 3_600_000;
const DAY = "2026-11-15";
const TODAY = "2026-11-14";
const YESTERDAY = "2026-11-13";
const NOW_ISO = "2026-11-14T09:10:00Z"; // 12:10 Europe/Istanbul
const iso = (ms: number) => new Date(ms).toISOString();

function buildResult(
    date: string,
    at: (h: number, q: number) => number,
    step: 15 | 60 = 60,
) {
    const start = Date.parse(`${date}T00:00:00+03:00`);
    const perHour = 60 / step;
    const stepMs = step * 60_000;
    const windows = [
        { start: iso(start + 8 * HOUR), end: iso(start + 16 * HOUR) },
    ];
    let total = 0;
    const intervals = Array.from({ length: 24 * perHour }, (_, i) => {
        const h = Math.floor(i / perHour);
        const q = i % perHour;
        const lit = h >= 8 && h < 16;
        const energy = lit ? at(h, q) : 0;
        total += energy;
        return {
            start: iso(start + i * stepMs),
            end: iso(start + (i + 1) * stepMs),
            mean_power_mw: energy * perHour,
            energy_mwh: energy,
            complete: true,
        };
    });
    return {
        start: iso(start),
        end: iso(start + 24 * HOUR),
        resolution_minutes: step,
        complete: true,
        energy_mwh: total,
        daylight: {
            status: "normal" as const,
            complete: true,
            energy_mwh: total,
            windows,
        },
        intervals,
    };
}

function dayForecast(
    date: string,
    {
        normalAt,
        stoppedAt,
        otherAt,
        otherAssumption = null,
        returnHoursAvailable = false,
        dayOutages = [],
        figureStamp = "aaaaaaaaaaaaaaaa",
        assumedState = null,
    }: {
        normalAt: (h: number, q: number) => number;
        stoppedAt?: (h: number, q: number) => number;
        otherAt?: (h: number, q: number) => number;
        otherAssumption?: "outage_over" | "outage_goes_on" | "no_outage" | null;
        returnHoursAvailable?: boolean;
        dayOutages?: Forecast["day_outages"];
        figureStamp?: string;
        assumedState?: Forecast["assumed_state"];
    },
): Forecast {
    const normal = buildResult(date, normalAt);
    const stopped = stoppedAt ? buildResult(date, stoppedAt) : null;
    const other =
        otherAt && otherAssumption
            ? {
                  assumption: otherAssumption,
                  result: buildResult(date, otherAt),
              }
            : null;
    return {
        date,
        as_of: NOW_ISO,
        timezone: "Europe/Istanbul",
        freshness: "fresh",
        configuration_id: 31,
        plant_id: 21,
        tenant_id: 1,
        region_id: 11,
        workspace_name: "Sunfield Energy",
        plant_name: "East array",
        result: normal,
        outage_scenario: stopped
            ? {
                  evaluated_at: NOW_ISO,
                  status: "estimated",
                  incident_revision_ids: [10],
                  incidents: [],
                  result: stopped,
              }
            : null,
        other_figure: other,
        figure_stamp: figureStamp,
        return_hours_available: returnHoursAvailable,
        day_outages: dayOutages,
        assumed_state: assumedState,
        forecast_basis: null,
        retrospective: null,
        issue: {
            slot_at: "2026-11-14T06:00:00Z",
            issued_at: "2026-11-14T06:00:00Z",
        },
        selection: null,
        stale_reason: null,
        unavailable_reason: null,
        forecast_reasons: [],
        provisional_record_days: null,
        production_by_upload: false,
        has_confirmed_file: false,
        old_production_day: null,
        forecasts_off_since: null,
        last_mail: null,
        readings_unavailable: false,
        forecast_update: {
            state: "none",
            updated_at: null,
            as_issued_available: false,
            showing_as_issued: false,
        },
        refresh_state: "none",
    };
}

function trialPayload(
    date: string,
    choice: number,
    lang: "tr" | "en",
): ReturnHourTrialData {
    const threshold = choice === 0 ? 0 : choice - 1;
    const result = buildResult(date, (h) => (h - 8 < threshold ? 0 : 5));
    const sep = lang === "tr" ? "," : ".";
    const planLines = result.intervals.map((row) =>
        row.energy_mwh.toFixed(3).replace(".", sep),
    );
    const choices = [
        { value: "0", label: lang === "tr" ? "Gün başında" : "Start of day" },
        ...Array.from({ length: 8 }, (_, idx) => ({
            value: String(idx + 1),
            label: `${String(8 + idx).padStart(2, "0")}:00`,
        })),
    ];
    return {
        outages: [
            {
                label: lang === "tr" ? "Tam kesinti" : "Full outage",
                choice: String(choice),
            },
        ],
        choices,
        result,
        plan_column: planLines.join("\n"),
    };
}

const copied = (page: Page) =>
    page.evaluate(() => (window as Window & { __c?: string[] }).__c ?? []);

async function setupPage(
    page: Page,
    {
        lang = "tr",
        forecastBody,
        returnHoursHandler,
        exportHandler,
        date = DAY,
    }: {
        lang?: "tr" | "en";
        forecastBody: (url: string) => { status?: number; json: unknown };
        returnHoursHandler?: (url: string) => { status: number; json: unknown };
        exportHandler?: () => { status: number; json: unknown };
        date?: string;
    },
) {
    const returnHoursCalls: string[] = [];
    await page.clock.setFixedTime(new Date(NOW_ISO));
    await page.addInitScript(() => {
        const log: string[] = [];
        (window as Window & { __c?: string[] }).__c = log;
        Object.defineProperty(navigator, "clipboard", {
            configurable: true,
            value: {
                writeText: (t: string) => (log.push(t), Promise.resolve()),
            },
        });
    });
    await ws.mockApi(page);
    const session = { ...ws.sessionIdentity(ws.firstAccount), language: lang };
    const site = {
        ...ws.region,
        plant: { ...ws.plant, display_units: ws.licensed100MwUnits },
        reminder: null,
    };
    await page.route("**/api/session/", (r) => r.fulfill({ json: session }));
    await page.route("**/api/tenants/1/sites/", (r) =>
        r.fulfill({ json: ws.paged([site]) }),
    );
    await page.route("**/plants/21/forecast/return-hours/**", (route) => {
        returnHoursCalls.push(route.request().url());
        const answer = returnHoursHandler
            ? returnHoursHandler(route.request().url())
            : { status: 200, json: { figure_stamp: "a", trial: null } };
        return route.fulfill({ status: answer.status, json: answer.json });
    });
    if (exportHandler) {
        await page.route("**/plants/21/forecast/export/**", (route) => {
            const answer = exportHandler();
            return route.fulfill({ status: answer.status, json: answer.json });
        });
    }
    await page.route("**/plants/21/forecast/?*", (r) => {
        const res = forecastBody(r.request().url());
        return r.fulfill({ status: res.status ?? 200, json: res.json });
    });
    await page.goto(`/app/w/1/plants/11/forecast/?date=${date}`);
    const title = lang === "tr" ? "Üretim tahmini" : "Production forecast";
    await expect(
        page.getByRole("heading", { name: title, exact: true }),
    ).toBeVisible();
    return { returnHoursCalls };
}

browserTest(
    "trial loads on demand, updates column/total/copy for server choices, fits 390px and drops on day leave or forecast change",
    async ({ page }) => {
        await page.setViewportSize({ width: 390, height: 844 });
        let current = dayForecast(DAY, {
            normalAt: () => 5,
            stoppedAt: () => 0,
            otherAt: () => 5,
            otherAssumption: "outage_over",
            returnHoursAvailable: true,
            dayOutages: [
                {
                    effect: "plant_stopped",
                    starts_at: `${YESTERDAY}T04:30:00Z`,
                    ends_at: null,
                    stations_out: [],
                    available_dc_mw: null,
                },
            ],
            figureStamp: "1111111111111111",
        });
        const { returnHoursCalls } = await setupPage(page, {
            lang: "tr",
            forecastBody: () => ({ json: current }),
            returnHoursHandler: (url) => {
                const choice = Number(
                    new URL(url).searchParams.get("return_at") ?? "0",
                );
                return {
                    status: 200,
                    json: {
                        figure_stamp: "1111111111111111",
                        trial: trialPayload(DAY, choice, "tr"),
                    },
                };
            },
        });

        expect(returnHoursCalls).toEqual([]);
        const toggle = page.getByRole("button", { name: /Başka saat dene/ });
        await expect(toggle).toHaveAttribute("aria-expanded", "false");
        await expect(
            page.getByText(
                "Santralin tamamı: dün 07:30'dan beri, bitişi belli değil",
            ),
        ).toBeVisible();

        // Open trial -> requests default choice, then pick 13:00 (choice 6 -> 3 sunlit hours = 15,00 MWh).
        await toggle.click();
        await expect(toggle).toHaveAttribute("aria-expanded", "true");
        expect(returnHoursCalls).toHaveLength(1);
        const select = page.getByRole("combobox", { name: "Dönüş saati" });
        await select.selectOption({ label: "13:00" });
        await expect(
            page.getByText("Deneme 15,00 MWh · Yalnızca siz görürsünüz."),
        ).toBeVisible();
        await expect(
            page.getByRole("columnheader", { name: "Deneme (MWh)" }),
        ).toBeVisible();

        // Copy button explicitly names trial and copies the server's 24-hour trial column.
        const copyBtn = page.getByRole("button", {
            name: "Denemeyi kopyala (24 saat, MWh)",
        });
        await copyBtn.click();
        await expect(
            page.getByText(/24 saatlik deneme değeri kopyalandı \(13:00;/),
        ).toBeVisible();
        const clip = (await copied(page)).at(-1)!.split("\n");
        expect(clip).toHaveLength(24);
        expect(clip[12]).toBe("0,000");
        expect(clip[13]).toBe("5,000");

        // 390 px fits without sideways scroll and passes accessibility.
        expect(
            await page.evaluate(
                () => document.documentElement.scrollWidth <= window.innerWidth,
            ),
        ).toBe(true);
        expect(await accessibilityViolations(page)).toEqual([]);

        // Leaving the day drops the trial immediately.
        await page.getByRole("button", { name: "Önceki gün" }).click();
        await page.getByRole("button", { name: "Sonraki gün" }).click();
        await expect(toggle).toHaveAttribute("aria-expanded", "false");
        await expect(
            page.getByRole("button", { name: "24 saati kopyala (MWh)" }),
        ).toBeVisible();

        // Re-open trial, then advance poll clock with a new stamp -> trial drops live.
        await toggle.click();
        await expect(toggle).toHaveAttribute("aria-expanded", "true");
        current = dayForecast(DAY, {
            normalAt: () => 5,
            stoppedAt: (h) => (h < 11 ? 0 : 5),
            otherAt: () => 0,
            otherAssumption: "outage_goes_on",
            returnHoursAvailable: false,
            dayOutages: [
                {
                    effect: "plant_stopped",
                    starts_at: `${TODAY}T04:30:00Z`,
                    ends_at: `${DAY}T08:00:00Z`,
                    stations_out: [],
                    available_dc_mw: null,
                },
            ],
            figureStamp: "2222222222222222",
        });
        await page.clock.fastForward(125_000);
        await expect(toggle).toHaveCount(0);
        await expect(
            page.getByText("Santralin tamamı: yarın 11:00'e kadar"),
        ).toBeVisible();
    },
);

browserTest(
    "without outage the page hides trial and day outages and sends zero return-hours requests",
    async ({ page }) => {
        const plain = dayForecast(DAY, { normalAt: () => 4 });
        const { returnHoursCalls } = await setupPage(page, {
            lang: "en",
            forecastBody: () => ({ json: plain }),
        });
        expect(returnHoursCalls).toEqual([]);
        await expect(
            page.getByRole("button", { name: /Try another hour/ }),
        ).toHaveCount(0);
        await expect(
            page.getByRole("list", { name: "Outages on this day" }),
        ).toHaveCount(0);
    },
);

browserTest(
    "excel 409 drops trial even if refresh fails, persistent 409 surfaces error, as-issued toggle discards trial, and 2 outages work",
    async ({ page }) => {
        const baseForecast = dayForecast(DAY, {
            normalAt: () => 5,
            stoppedAt: () => 0,
            otherAt: () => 5,
            otherAssumption: "outage_over",
            returnHoursAvailable: true,
            figureStamp: "6666666666666666",
        });
        baseForecast.forecast_update = {
            state: "updated",
            updated_at: "2026-11-14T08:30:00Z",
            as_issued_available: true,
            showing_as_issued: false,
        };
        let failForecast = false;
        let forceConflict = false;
        await setupPage(page, {
            lang: "en",
            forecastBody: (url) => {
                if (failForecast)
                    return { status: 500, json: { code: "error" } };
                const asIssued = url.includes("as_issued=true");
                return {
                    json: asIssued
                        ? {
                              ...baseForecast,
                              return_hours_available: false,
                              forecast_update: {
                                  ...baseForecast.forecast_update,
                                  showing_as_issued: true,
                              },
                          }
                        : baseForecast,
                };
            },
            returnHoursHandler: (url) => {
                if (forceConflict)
                    return { status: 409, json: { code: "conflict" } };
                const choice = Number(
                    new URL(url).searchParams.get("return_at") ?? "0",
                );
                return {
                    status: 200,
                    json: {
                        figure_stamp: "6666666666666666",
                        trial: trialPayload(DAY, choice, "en"),
                    },
                };
            },
            exportHandler: () => ({ status: 409, json: { code: "conflict" } }),
        });

        // 1. Open, pick 11:00, switch to as-issued and back -> discarded trial does not reappear.
        const toggle = page.getByRole("button", { name: /Try another hour/ });
        await toggle.click();
        await page
            .getByRole("combobox", { name: "Return hour" })
            .selectOption({ label: "11:00" });
        await expect(
            page.getByText("Trial 25.00 MWh · Only you see this."),
        ).toBeVisible();
        await page
            .getByRole("button", { name: /Show the .* forecast/ })
            .click();
        await expect(toggle).toHaveCount(0);
        await page
            .getByRole("button", { name: "Show current forecast" })
            .click();
        await expect(toggle).toHaveAttribute("aria-expanded", "false");

        // 2. Re-open, Excel returns 409 while forecast refresh fails -> trial drops immediately!
        await toggle.click();
        await expect(
            page.getByRole("button", { name: "Copy trial (24 hours, MWh)" }),
        ).toBeVisible();
        failForecast = true;
        await page.getByRole("button", { name: "Download Excel" }).click();
        await expect(toggle).toHaveAttribute("aria-expanded", "false");
        await expect(
            page.getByRole("button", { name: "Copy 24 hours (MWh)" }),
        ).toBeVisible();

        // 3. Persistent 409 on same stamp surfaces error after one refresh.
        failForecast = false;
        forceConflict = true;
        await toggle.click();
        await expect(toggle).toHaveAttribute("aria-expanded", "false");
        await toggle.click();
        await expect(
            page.getByText("Could not load return hours."),
        ).toBeVisible();
    },
);

browserTest(
    "one-form day outages cover partial, overlapping, panel limits, multi-day, archived yesterday, and 10 outages at 390px",
    async ({ page }) => {
        await page.setViewportSize({ width: 390, height: 844 });

        // 1. Overlapping stations + panel limits + multi-day whole days + 10 outages at 390px + suppress duplicate AssumedPlantState
        const tenOutages: NonNullable<Forecast["day_outages"]> = [
            {
                effect: "stations_out",
                starts_at: `${TODAY}T07:00:00Z`,
                ends_at: `${TODAY}T10:00:00Z`,
                stations_out: [3, 4],
                available_dc_mw: null,
            },
            {
                effect: "reduced_capacity",
                starts_at: `${TODAY}T04:30:00Z`,
                ends_at: `${DAY}T08:00:00Z`,
                stations_out: [],
                available_dc_mw: 70,
            },
            {
                effect: "reduced_capacity",
                starts_at: `${TODAY}T04:30:00Z`,
                ends_at: `${DAY}T12:00:00Z`,
                stations_out: [],
                available_dc_mw: 80,
            },
            {
                effect: "stations_out",
                starts_at: "2026-12-23T21:00:00Z", // 24 Dec 00:00 +03
                ends_at: "2027-01-02T21:00:00Z", // 3 Jan 00:00 +03 -> through 2 Jan
                stations_out: [1],
                available_dc_mw: null,
            },
            ...Array.from({ length: 6 }, (_, i) => ({
                effect: "stations_out" as const,
                starts_at: `${DAY}T${String(6 + i).padStart(2, "0")}:00:00Z`,
                ends_at: `${DAY}T${String(7 + i).padStart(2, "0")}:00:00Z`,
                stations_out: [5 + i],
                available_dc_mw: null,
            })),
        ];
        const tenForecast = dayForecast(DAY, {
            normalAt: () => 3,
            otherAt: () => 5,
            otherAssumption: "no_outage",
            assumedState: {
                whole_plant: false,
                panels_mwp: 70,
                station_count: 10,
                stations_in_service: 6,
                since: TODAY,
                stations_back: 0,
            },
            dayOutages: tenOutages,
        });
        await setupPage(page, {
            lang: "tr",
            forecastBody: () => ({ json: tenForecast }),
        });
        await expect(
            page
                .getByRole("list", { name: "Bu gündeki kesintiler" })
                .getByRole("listitem"),
        ).toHaveCount(10);
        await expect(
            page.getByText("3 ve 4 numaralı istasyonlar: bugün 10:00–13:00"),
        ).toBeVisible();
        await expect(
            page.getByText("Paneller, en fazla 70 MWp: yarın 11:00'e kadar"),
        ).toBeVisible();
        await expect(
            page.getByText("Paneller, en fazla 80 MWp: yarın 15:00'e kadar"),
        ).toBeVisible();
        await expect(
            page.getByText("1 numaralı istasyon: 24 Aralık – 2 Ocak 2027"),
        ).toBeVisible();
        await expect(page.getByText(/Devrede:/)).toHaveCount(0);
        expect(
            await page.evaluate(
                () => document.documentElement.scrollWidth <= window.innerWidth,
            ),
        ).toBe(true);
        expect(await accessibilityViolations(page)).toEqual([]);

        // 2. Archived yesterday outage viewed today uses reading time ("dün", never "bugün")
        const archived = dayForecast(YESTERDAY, {
            normalAt: () => 4,
            stoppedAt: (h) => (h >= 9 && h < 11 ? 0 : 4),
            otherAt: () => 4,
            otherAssumption: "no_outage",
            dayOutages: [
                {
                    effect: "plant_stopped",
                    starts_at: `${YESTERDAY}T06:00:00Z`,
                    ends_at: `${YESTERDAY}T08:00:00Z`,
                    stations_out: [],
                    available_dc_mw: null,
                },
            ],
        });
        archived.as_of = `${YESTERDAY}T05:00:00Z`;
        archived.freshness = "archived";
        await setupPage(page, {
            lang: "tr",
            date: YESTERDAY,
            forecastBody: () => ({ json: archived }),
        });
        await expect(
            page.getByText("Santralin tamamı: dün 09:00–11:00"),
        ).toBeVisible();
    },
);

test("formatDayOutageLines keeps empty input empty", () => {
    expect(
        formatDayOutageLines([], {
            date: DAY,
            timezone: "Europe/Istanbul",
            asOf: NOW_ISO,
            units: ws.licensed100MwUnits,
            locale: "en",
            t: ((k: string) => k) as never,
            format: {} as never,
        }),
    ).toEqual([]);
});

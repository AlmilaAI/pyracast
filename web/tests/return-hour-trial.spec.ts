import { expect, test, type Page } from "@playwright/test";
import { formatDayOutageLines } from "../src/features/forecast/panel/day-outages";
import {
    applyTrialIntervals,
    outageControlLabels,
    trialChoices,
    trialDayTotal,
    trialMask,
    trialPlanColumn,
    type ReturnHourStates,
} from "../src/features/forecast/panel/return-hour-trial";
import type { Forecast } from "../src/lib/api";
import { formatSummaryQuantity } from "../src/lib/format/number";
import { accessibilityViolations } from "./support/accessibility";
import { test as browserTest } from "./support/test";
import * as ws from "./support/workspace";

const HOUR = 3_600_000;
const DAY = "2026-11-15";
const TODAY = "2026-11-14";
const NOW_ISO = "2026-11-14T09:10:00Z"; // 12:10 Europe/Istanbul
const iso = (ms: number) => new Date(ms).toISOString();

function dayForecast(
    date: string,
    {
        step = 60,
        normalAt,
        stoppedAt,
        otherAt,
        otherAssumption = null,
        returnHoursAvailable = false,
        dayOutages = [],
        figureStamp = "aaaaaaaaaaaaaaaa",
        assumedState = null,
    }: {
        step?: 15 | 60;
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
    const start = Date.parse(`${date}T00:00:00+03:00`);
    const perHour = 60 / step;
    const stepMs = step * 60_000;
    const windows = [
        { start: iso(start + 8 * HOUR), end: iso(start + 16 * HOUR) },
    ];
    const buildResult = (fn: (h: number, q: number) => number) => {
        let total = 0;
        const intervals = Array.from({ length: 24 * perHour }, (_, i) => {
            const h = Math.floor(i / perHour);
            const q = i % perHour;
            const energy = h >= 8 && h < 16 ? fn(h, q) : 0;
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
    };
    const normal = buildResult(normalAt);
    const stopped = stoppedAt ? buildResult(stoppedAt) : null;
    const other =
        otherAt && otherAssumption
            ? { assumption: otherAssumption, result: buildResult(otherAt) }
            : null;
    return ws.answer("PlantForecastOutput", {
        date,
        as_of: NOW_ISO,
        timezone: "Europe/Istanbul",
        freshness: "fresh",
        configuration_id: 31,
        forecast_reasons: [],
        figure_stamp: figureStamp,
        return_hours_available: returnHoursAvailable,
        day_outages: dayOutages,
        assumed_state: assumedState,
        outage_scenario: stopped
            ? {
                  status: "estimated",
                  evaluated_at: NOW_ISO,
                  incident_revision_ids: [10],
                  incidents: [],
                  result: stopped,
              }
            : null,
        other_figure: other,
        result: normal,
    }) as Forecast;
}

function buildStates(
    date: string,
    outages: ReturnHourStates["outages"],
    maskEnergies: readonly ((h: number) => number)[],
    step: 15 | 60 = 60,
): ReturnHourStates {
    const start = Date.parse(`${date}T00:00:00+03:00`);
    const hours = Array.from({ length: 8 }, (_, idx) =>
        iso(start + (8 + idx) * HOUR),
    );
    const hourly_states = maskEnergies.map((fn) => {
        const record: Record<string, number> = {};
        for (let h = 0; h < 24; h++) {
            record[iso(start + h * HOUR)] = h >= 8 && h < 16 ? fn(h) : 0;
        }
        return record;
    });
    const quarter_states =
        step === 15
            ? maskEnergies.map((fn) => {
                  const record: Record<string, number> = {};
                  for (let i = 0; i < 96; i++) {
                      const h = Math.floor(i / 4);
                      record[iso(start + i * 15 * 60_000)] =
                          h >= 8 && h < 16 ? fn(h) / 4 : 0;
                  }
                  return record;
              })
            : undefined;
    return { outages, hours, hourly_states, quarter_states };
}

test("return-hour trial math matches bitmask, totals, intervals, quarter hours and 24-hour copy", () => {
    const states = buildStates(
        DAY,
        [
            {
                effect: "stations_out",
                stations_out: [1, 2, 3, 4],
                available_dc_mw: null,
            },
            {
                effect: "plant_stopped",
                stations_out: [],
                available_dc_mw: null,
            },
        ],
        [
            () => 10, // mask 0: both over
            () => 6, // mask 1: outage 0 running
            () => 0, // mask 2: outage 1 (full stop) running
            () => 0, // mask 3: both running
        ],
        15,
    );
    // Outage 0 returns at hour index 5 (13:00), outage 1 returns at hour index 3 (11:00).
    // Hours 0..2: mask 3 (0), hours 3..4: mask 1 (6), hours 5..7: mask 0 (10).
    expect(trialMask([5, 3], 2)).toBe(3);
    expect(trialMask([5, 3], 3)).toBe(1);
    expect(trialMask([5, 3], 5)).toBe(0);
    expect(trialDayTotal(states, [5, 3])).toBe(2 * 6 + 3 * 10);

    const choices = trialChoices(
        states.hours,
        (s) => s.slice(11, 16),
        "Start of day",
    );
    expect(choices[0]).toEqual({
        value: "start",
        threshold: 0,
        label: "Start of day",
    });
    expect(choices).toHaveLength(9);

    const forecast = dayForecast(DAY, {
        step: 15,
        normalAt: () => 1.5,
        stoppedAt: () => 0,
        otherAt: () => 2.5,
        otherAssumption: "outage_over",
    });
    const applied = applyTrialIntervals(
        forecast.result!.intervals!,
        states,
        [5, 3],
        { resolutionMinutes: 15, date: DAY, timezone: "Europe/Istanbul" },
    );
    const h11q0 = applied.find((r) => r.start === `${DAY}T08:00:00.000Z`)!;
    expect(h11q0.other_energy_mwh).toBe(1.5);
    expect(h11q0.other_mean_power_mw).toBe(6);

    const copied = trialPlanColumn(
        forecast,
        states,
        [5, 3],
        ws.licensed100MwUnits,
        "tr",
    )!.split("\n");
    expect(copied).toHaveLength(24);
    expect([copied[10], copied[11], copied[13]]).toEqual([
        "0,000",
        "6,000",
        "10,000",
    ]);

    expect(
        outageControlLabels(
            [
                {
                    effect: "plant_stopped",
                    stations_out: [],
                    available_dc_mw: null,
                },
                {
                    effect: "plant_stopped",
                    stations_out: [],
                    available_dc_mw: null,
                },
                {
                    effect: "stations_out",
                    stations_out: [1, 2, 3, 4],
                    available_dc_mw: null,
                },
            ],
            {
                formatPanels: (mw) => `${mw} MWp`,
                fullLabel: "Full outage",
                stationsLabel: (count, numbers) =>
                    `${count > 1 ? "Stations" : "Station"} ${numbers}`,
                panelsLabel: (p) => `In service: ${p}`,
            },
        ),
    ).toEqual(["Full outage (1)", "Full outage (2)", "Stations 1–4"]);
});

const readCopied = (page: Page) =>
    page.evaluate(() => (window as Window & { __c?: string[] }).__c ?? []);

async function setupPage(
    page: Page,
    {
        lang = "tr",
        forecastBody,
        returnHoursHandler,
        date = DAY,
    }: {
        lang?: "tr" | "en";
        forecastBody: () => Forecast;
        returnHoursHandler?: (url: string) => { status: number; json: unknown };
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
            : {
                  status: 200,
                  json: {
                      figure_stamp: "aaaaaaaaaaaaaaaa",
                      return_hours: null,
                  },
              };
        return route.fulfill({ status: answer.status, json: answer.json });
    });
    await page.route("**/plants/21/forecast/?*", (r) =>
        r.fulfill({ json: forecastBody() }),
    );
    await page.goto(`/app/w/1/plants/11/forecast/?date=${date}`);
    const title = lang === "tr" ? "Üretim tahmini" : "Production forecast";
    await expect(
        page.getByRole("heading", { name: title, exact: true }),
    ).toBeVisible();
    return { returnHoursCalls };
}

browserTest(
    "trial stays closed until opened, updates column/total/copy, fits 390px and drops when forecast changes",
    async ({ page }) => {
        let current = dayForecast(DAY, {
            normalAt: () => 5,
            stoppedAt: () => 0,
            otherAt: () => 5,
            otherAssumption: "outage_over",
            returnHoursAvailable: true,
            dayOutages: [
                {
                    effect: "plant_stopped",
                    starts_at: `${TODAY}T04:30:00Z`,
                    ends_at: null,
                    stations_out: [],
                    available_dc_mw: null,
                },
            ],
            figureStamp: "1111111111111111",
        });
        const states = buildStates(
            DAY,
            [
                {
                    effect: "plant_stopped",
                    stations_out: [],
                    available_dc_mw: null,
                },
            ],
            [() => 5, () => 0],
        );

        await page.setViewportSize({ width: 390, height: 844 });
        const { returnHoursCalls } = await setupPage(page, {
            lang: "tr",
            forecastBody: () => current,
            returnHoursHandler: () => ({
                status: 200,
                json: {
                    figure_stamp: "1111111111111111",
                    return_hours: states,
                },
            }),
        });

        // Closed by default: zero return-hours requests on page load.
        expect(returnHoursCalls).toEqual([]);
        const toggle = page.getByRole("button", { name: /Başka saat dene/ });
        await expect(toggle).toHaveAttribute("aria-expanded", "false");
        await expect(
            page.getByRole("button", { name: "24 saati kopyala (MWh)" }),
        ).toBeVisible();

        // Open via keyboard; single on-demand request fires.
        await toggle.focus();
        await page.keyboard.press("Enter");
        await expect(toggle).toHaveAttribute("aria-expanded", "true");
        expect(returnHoursCalls).toHaveLength(1);
        expect(returnHoursCalls[0]).toContain(
            "expected_stamp=1111111111111111",
        );

        const select = page.getByLabel("Dönüş saati");
        await expect(select).toBeVisible();
        await select.selectOption({ label: "13:00" });

        // Hours 08..12 (5 hours) are 0; hours 13..15 (3 hours) are 5 => total 15,00 MWh.
        await expect(
            page.getByText("Deneme 15,00 MWh · Yalnızca siz görürsünüz."),
        ).toBeVisible();
        await expect(
            page.locator("table.forecast-interval-table th", {
                hasText: "Deneme",
            }),
        ).toBeVisible();

        // Copy button clearly copies the trial column.
        const copyTrial = page.getByRole("button", {
            name: "Denemeyi kopyala (24 saat, MWh)",
            exact: true,
        });
        await copyTrial.click();
        const copied = (await readCopied(page))[0]!.split("\n");
        expect(copied).toHaveLength(24);
        expect([copied[12], copied[13]]).toEqual(["0,000", "5,000"]);
        await expect(
            page.getByText(/24 saatlik deneme değeri kopyalandı.*13:00/),
        ).toBeVisible();

        // 390 px fits without sideways scroll and passes accessibility.
        const fits = await page.evaluate(
            () => document.documentElement.scrollWidth <= window.innerWidth,
        );
        expect(fits).toBe(true);
        expect(await accessibilityViolations(page)).toEqual([]);

        // Leaving the day drops the trial immediately.
        await page.getByRole("button", { name: "Önceki gün" }).click();
        await page.getByRole("button", { name: "Sonraki gün" }).click();
        await expect(toggle).toHaveAttribute("aria-expanded", "false");
        await expect(
            page.getByRole("button", { name: "24 saati kopyala (MWh)" }),
        ).toBeVisible();

        // Re-open trial, then advance poll clock so a new figure_stamp arrives while open -> trial drops live.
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
            page.getByText("Santralin tamamı yarın 11:00'de dönecek."),
        ).toBeVisible();
        await expect(
            page.getByRole("button", { name: "24 saati kopyala (MWh)" }),
        ).toBeVisible();
    },
);

browserTest(
    "without outage the page hides trial and day outages and sends zero return-hours requests",
    async ({ page }) => {
        const plain = dayForecast(DAY, { normalAt: () => 4 });
        const { returnHoursCalls } = await setupPage(page, {
            lang: "en",
            forecastBody: () => plain,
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
    "day outages render exact Turkish/English lines for partial, overlapping, planned, ended, and 10 outages at 390px",
    async ({ page }) => {
        await page.setViewportSize({ width: 390, height: 844 });

        // 1. Exact example from design/order: stations 1,2,3,4 returning tomorrow 11:00 + no duplicate AssumedPlantState
        const partial = dayForecast(DAY, {
            normalAt: () => 4,
            otherAt: () => 5,
            otherAssumption: "outage_goes_on",
            assumedState: {
                whole_plant: false,
                panels_mwp: 6,
                station_count: 10,
                stations_in_service: 6,
                since: TODAY,
                stations_back: 0,
            },
            dayOutages: [
                {
                    effect: "stations_out",
                    starts_at: `${TODAY}T04:30:00Z`,
                    ends_at: `${DAY}T08:00:00Z`,
                    stations_out: [1, 2, 3, 4],
                    available_dc_mw: null,
                },
            ],
        });
        await setupPage(page, { lang: "tr", forecastBody: () => partial });
        await expect(
            page.getByText(
                "1, 2, 3 ve 4 numaralı istasyonlar yarın 11:00'de dönecek.",
            ),
        ).toBeVisible();
        await expect(page.getByText(/Devrede:/)).toHaveCount(0);

        // 2. Overlapping + planned + 10 outages at 390 px
        const tenOutages: NonNullable<Forecast["day_outages"]> = [
            {
                effect: "stations_out",
                starts_at: `${TODAY}T04:30:00Z`,
                ends_at: `${DAY}T08:00:00Z`,
                stations_out: [1, 2],
                available_dc_mw: null,
            },
            {
                effect: "stations_out",
                starts_at: `${TODAY}T04:30:00Z`,
                ends_at: `${DAY}T12:00:00Z`,
                stations_out: [2, 3],
                available_dc_mw: null,
            },
            {
                effect: "plant_stopped",
                starts_at: `${DAY}T07:00:00Z`,
                ends_at: `${DAY}T10:00:00Z`,
                stations_out: [],
                available_dc_mw: null,
            },
            ...Array.from({ length: 7 }, (_, i) => ({
                effect: "stations_out" as const,
                starts_at: `${DAY}T${String(6 + i).padStart(2, "0")}:00:00Z`,
                ends_at: `${DAY}T${String(7 + i).padStart(2, "0")}:00:00Z`,
                stations_out: [4 + i],
                available_dc_mw: null,
            })),
        ];
        const tenForecast = dayForecast(DAY, {
            normalAt: () => 3,
            otherAt: () => 5,
            otherAssumption: "no_outage",
            dayOutages: tenOutages,
        });
        await setupPage(page, { lang: "tr", forecastBody: () => tenForecast });
        const listItems = page
            .getByRole("list", { name: "Bu gündeki kesintiler" })
            .getByRole("listitem");
        await expect(listItems).toHaveCount(10);
        // Overlapping outage 1 says "yarın 11:00'e kadar devre dışı" (does NOT claim station 2 returns at 11:00).
        await expect(
            page.getByText(
                "1 ve 2 numaralı istasyonlar yarın 11:00'e kadar devre dışı.",
            ),
        ).toBeVisible();
        await expect(
            page.getByText(
                "2 ve 3 numaralı istasyonlar yarın 15:00'te dönecek.",
            ),
        ).toBeVisible();
        await expect(
            page.getByText("Santralin tamamı yarın 10:00–13:00 arası duracak."),
        ).toBeVisible();
        const fits = await page.evaluate(
            () => document.documentElement.scrollWidth <= window.innerWidth,
        );
        expect(fits).toBe(true);
        expect(await accessibilityViolations(page)).toEqual([]);

        // 3. Stop that ended earlier today (viewed on today) uses past tense.
        const endedToday = dayForecast(TODAY, {
            normalAt: () => 4,
            stoppedAt: (h) => (h < 10 ? 0 : 4),
            otherAt: () => 4,
            otherAssumption: "no_outage",
            dayOutages: [
                {
                    effect: "plant_stopped",
                    starts_at: `${TODAY}T04:30:00Z`,
                    ends_at: `${TODAY}T07:00:00Z`,
                    stations_out: [],
                    available_dc_mw: null,
                },
            ],
        });
        await setupPage(page, {
            lang: "tr",
            date: TODAY,
            forecastBody: () => endedToday,
        });
        await expect(
            page.getByText("Santralin tamamı bugün 07:30–10:00 arası durdu."),
        ).toBeVisible();
    },
);

browserTest(
    "trial handles 409 on open by refreshing and supports two concurrent outages with retry on failure",
    async ({ page }) => {
        const openForecast = dayForecast(DAY, {
            normalAt: () => 5,
            stoppedAt: () => 0,
            otherAt: () => 5,
            otherAssumption: "outage_over",
            returnHoursAvailable: true,
            figureStamp: "3333333333333333",
        });
        const refreshedForecast = dayForecast(DAY, {
            normalAt: () => 5,
            figureStamp: "4444444444444444",
        });
        let phase: "stale" | "refreshed" = "stale";
        await setupPage(page, {
            lang: "en",
            forecastBody: () =>
                phase === "stale" ? openForecast : refreshedForecast,
            returnHoursHandler: () => {
                phase = "refreshed";
                return { status: 409, json: { code: "conflict" } };
            },
        });
        await page.getByRole("button", { name: /Try another hour/ }).click();
        await expect(
            page.getByRole("button", { name: /Try another hour/ }),
        ).toHaveCount(0);

        // Two open outages + transient 500 -> Retry succeeds -> two selectors update totals cleanly.
        const twoOutagesForecast = dayForecast(DAY, {
            normalAt: () => 5,
            stoppedAt: () => 2,
            otherAt: () => 5,
            otherAssumption: "outage_over",
            returnHoursAvailable: true,
            figureStamp: "5555555555555555",
        });
        const hrs = Array.from({ length: 10 }, (_, idx) =>
            iso(Date.parse(`${DAY}T00:00:00+03:00`) + (7 + idx) * HOUR),
        );
        const byHour = (v: number) =>
            Object.fromEntries(hrs.map((h) => [h, v]));
        const twoStates: ReturnHourStates = {
            outages: [
                {
                    effect: "stations_out",
                    stations_out: [1, 2],
                    available_dc_mw: null,
                },
                {
                    effect: "reduced_capacity",
                    stations_out: [],
                    available_dc_mw: 80,
                },
            ],
            hours: hrs,
            hourly_states: [byHour(5), byHour(4), byHour(3), byHour(2)],
            quarter_states: [],
        };
        let attempts = 0;
        await setupPage(page, {
            lang: "en",
            forecastBody: () => twoOutagesForecast,
            returnHoursHandler: () => {
                attempts += 1;
                if (attempts === 1) {
                    return { status: 500, json: { code: "error" } };
                }
                return {
                    status: 200,
                    json: {
                        figure_stamp: "5555555555555555",
                        return_hours: twoStates,
                    },
                };
            },
        });
        await page.getByRole("button", { name: /Try another hour/ }).click();
        await expect(
            page.getByText("Could not load return hours."),
        ).toBeVisible();
        await page.getByRole("button", { name: "Try again" }).click();
        const selects = page.getByRole("combobox", { name: /Return hour/ });
        await expect(selects).toHaveCount(2);
        await selects.nth(0).selectOption({ label: "12:00" });
        await selects.nth(1).selectOption({ label: "15:00" });
        // First 5h mask=3 (2 MWh), next 3h mask=2 (3 MWh), last 2h mask=0 (5 MWh) -> 10 + 9 + 10 = 29 MWh.
        await expect(
            page.getByText("Trial 29.00 MWh · Only you see this."),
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

test("trialDayTotal sums exact decimals at half-way rounding boundaries (7 * 10.035 = 70.25 MWh)", () => {
    const hrs = Array.from({ length: 7 }, (_, i) =>
        iso(Date.parse(`${DAY}T00:00:00+03:00`) + (8 + i) * HOUR),
    );
    const states: ReturnHourStates = {
        outages: [
            {
                effect: "plant_stopped",
                stations_out: [],
                available_dc_mw: null,
            },
        ],
        hours: hrs,
        hourly_states: [
            Object.fromEntries(hrs.map((h) => [h, 10.035])),
            Object.fromEntries(hrs.map((h) => [h, 0])),
        ],
        quarter_states: [],
    };
    const total = trialDayTotal(states, [0]);
    expect(total).toBe(70.245);
    expect(formatSummaryQuantity("en", total, ws.licensed100MwUnits)).toBe(
        "70.25\u00a0MWh",
    );
});

browserTest(
    "excel 409 invalidates active trial even if refresh fails, persistent 409 shows error, and as-issued toggle never restores a discarded trial",
    async ({ page }) => {
        const hrs = Array.from({ length: 8 }, (_, i) =>
            iso(Date.parse(`${DAY}T00:00:00+03:00`) + (8 + i) * HOUR),
        );
        const states: ReturnHourStates = {
            outages: [
                {
                    effect: "plant_stopped",
                    stations_out: [],
                    available_dc_mw: null,
                },
            ],
            hours: hrs,
            hourly_states: [
                Object.fromEntries(hrs.map((h) => [h, 5])),
                Object.fromEntries(hrs.map((h) => [h, 0])),
            ],
            quarter_states: [],
        };
        const baseForecast = dayForecast(DAY, {
            normalAt: () => 5,
            stoppedAt: () => 0,
            otherAt: () => 5,
            otherAssumption: "outage_over",
            returnHoursAvailable: true,
            figureStamp: "6666666666666666",
        });
        baseForecast.issue = {
            slot_at: "2026-11-14T06:00:00Z",
            issued_at: "2026-11-14T06:00:00Z",
        };
        baseForecast.forecast_update = {
            state: "updated",
            updated_at: "2026-11-14T08:30:00Z",
            as_issued_available: true,
            showing_as_issued: false,
        };

        // 1. Open trial, select 11:00, switch to as-issued and back -> trial stays discarded (not restored).
        let rhCalls = 0;
        let failForecast = false;
        let forceConflict = false;
        await page.clock.setFixedTime(new Date(NOW_ISO));
        await ws.mockApi(page);
        const session = {
            ...ws.sessionIdentity(ws.firstAccount),
            language: "en",
        };
        const site = {
            ...ws.region,
            plant: { ...ws.plant, display_units: ws.licensed100MwUnits },
            reminder: null,
        };
        await page.route("**/api/session/", (r) =>
            r.fulfill({ json: session }),
        );
        await page.route("**/api/tenants/1/sites/", (r) =>
            r.fulfill({ json: ws.paged([site]) }),
        );
        await page.route("**/plants/21/forecast/return-hours/**", (r) => {
            rhCalls += 1;
            if (forceConflict)
                return r.fulfill({ status: 409, json: { code: "conflict" } });
            return r.fulfill({
                status: 200,
                json: {
                    figure_stamp: "6666666666666666",
                    return_hours: states,
                },
            });
        });
        await page.route("**/plants/21/forecast/export/**", (r) =>
            r.fulfill({ status: 409, json: { code: "conflict" } }),
        );
        await page.route("**/plants/21/forecast/?*", (r) => {
            if (failForecast)
                return r.fulfill({ status: 500, json: { code: "error" } });
            const asIssued = r.request().url().includes("as_issued=true");
            return r.fulfill({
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
            });
        });
        await page.goto(`/app/w/1/plants/11/forecast/?date=${DAY}`);
        const toggle = page.getByRole("button", { name: /Try another hour/ });
        await toggle.click();
        const select = page.getByRole("combobox", { name: "Return hour" });
        await select.selectOption({ label: "11:00" });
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
        await expect(
            page.getByRole("button", { name: "Copy 24 hours (MWh)" }),
        ).toBeVisible();

        // 2. Re-open trial (fresh request), then Excel returns 409 while forecast refresh fails (500) -> trial drops immediately!
        await toggle.click();
        expect(rhCalls).toBe(2);
        await expect(
            page.getByRole("button", { name: "Copy trial (24 hours, MWh)" }),
        ).toBeVisible();
        failForecast = true;
        await page.getByRole("button", { name: "Download Excel" }).click();
        await expect(toggle).toHaveAttribute("aria-expanded", "false");
        await expect(
            page.getByRole("button", { name: "Copy 24 hours (MWh)" }),
        ).toBeVisible();

        // 3. Persistent 409 on same figure_stamp exposes failure after one refresh instead of silently closing forever.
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
    "archived yesterday outage uses reading time (past tense) and overlapping panel limits do not contradict each other",
    async ({ page }) => {
        // 1. Yesterday (2026-11-13) viewed on 2026-11-14 with stale as_of from yesterday morning -> past tense "dün ... durdu."
        const yesterday = "2026-11-13";
        const archived = dayForecast(yesterday, {
            normalAt: () => 4,
            stoppedAt: (h) => (h >= 9 && h < 11 ? 0 : 4),
            otherAt: () => 4,
            otherAssumption: "no_outage",
            dayOutages: [
                {
                    effect: "plant_stopped",
                    starts_at: `${yesterday}T06:00:00Z`,
                    ends_at: `${yesterday}T08:00:00Z`,
                    stations_out: [],
                    available_dc_mw: null,
                },
            ],
        });
        archived.as_of = `${yesterday}T05:00:00Z`;
        archived.freshness = "archived";
        await setupPage(page, {
            lang: "tr",
            date: yesterday,
            forecastBody: () => archived,
        });
        await expect(
            page.getByText("Santralin tamamı dün 09:00–11:00 arası durdu."),
        ).toBeVisible();

        // 2. Overlapping panel limits (70 MWp and 80 MWp) both describe caps rather than contradictory working capacities.
        const limitsForecast = dayForecast(DAY, {
            normalAt: () => 3,
            otherAt: () => 5,
            otherAssumption: "outage_goes_on",
            dayOutages: [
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
            ],
        });
        await setupPage(page, {
            lang: "tr",
            forecastBody: () => limitsForecast,
        });
        await expect(
            page.getByText("Panel gücü yarın 11:00'e kadar en fazla 70 MWp."),
        ).toBeVisible();
        await expect(
            page.getByText("Panel gücü yarın 15:00'e kadar en fazla 80 MWp."),
        ).toBeVisible();
    },
);

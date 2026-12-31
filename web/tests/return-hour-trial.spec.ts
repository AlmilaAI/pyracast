import { expect, test, type Page } from "@playwright/test";
import { formatDayOutageLines } from "../src/features/forecast/panel/day-outages";
import type { ReturnHourTrialData } from "../src/features/forecast/panel/use-return-hour-trial";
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
        answered_at: NOW_ISO,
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

async function delayClipboard(page: Page, prior?: string) {
    await page.evaluate((prior) => {
        const state = window as Window & {
            __c?: string[];
            finish?: () => void;
        };
        if (prior) state.__c!.push(prior);
        navigator.clipboard.writeText = (text) =>
            new Promise<void>((resolve) => {
                state.__c!.push(text);
                state.finish = resolve;
            });
    }, prior);
}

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
        forecastBody: (
            url: string,
        ) =>
            | { status?: number; json: unknown }
            | Promise<{ status?: number; json: unknown }>;
        returnHoursHandler?: (
            url: string,
        ) =>
            | { status: number; json: unknown }
            | Promise<{ status: number; json: unknown }>;
        exportHandler?: (
            url: string,
        ) =>
            | { status: number; json: unknown }
            | Promise<{ status: number; json: unknown }>;
        date?: string;
    },
) {
    const returnHoursCalls: string[] = [];
    const forecastCalls: string[] = [];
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
    await page.route("**/plants/21/forecast/return-hours/**", async (route) => {
        returnHoursCalls.push(route.request().url());
        const answer = returnHoursHandler
            ? await returnHoursHandler(route.request().url())
            : { status: 200, json: { figure_stamp: "a", trial: null } };
        return route.fulfill({ status: answer.status, json: answer.json });
    });
    if (exportHandler) {
        await page.route("**/plants/21/forecast/export/**", async (route) => {
            const answer = await exportHandler(route.request().url());
            return route.fulfill({ status: answer.status, json: answer.json });
        });
    }
    await page.route("**/plants/21/forecast/?*", async (r) => {
        forecastCalls.push(r.request().url());
        const res = await forecastBody(r.request().url());
        return r.fulfill({ status: res.status ?? 200, json: res.json });
    });
    await page.goto(`/app/w/1/plants/11/forecast/?date=${date}`);
    await expect(page.locator("section.panel h2").first()).toBeVisible();
    return { returnHoursCalls, forecastCalls };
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
            page.getByRole("columnheader", { name: "Deneme" }),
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
        await page.getByRole("button", { name: "Bugün", exact: true }).click();
        await page.getByRole("button", { name: "Yarın", exact: true }).click();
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
    "Excel 409 blocks ordinary plan writes until the replacement is displayed",
    async ({ page }) => {
        const held = Promise.withResolvers<void>();
        let forecast = dayForecast(DAY, { normalAt: () => 5 });
        let hold = false;
        const { forecastCalls } = await setupPage(page, {
            lang: "en",
            forecastBody: async () => {
                if (hold) await held.promise;
                return { json: forecast };
            },
            exportHandler: () => ({ status: 409, json: { code: "conflict" } }),
        });
        const copy = page.getByRole("button", { name: "Copy 24 hours (MWh)" });
        const download = page.getByRole("button", { name: "Download Excel" });
        await copy.click();
        await expect(page.getByText(/Copied 24 hourly/)).toBeVisible();
        expect((await copied(page))[0]!.split("\n")[12]).toBe("5.000");
        hold = true;
        await download.click();
        await expect.poll(() => forecastCalls.length).toBeGreaterThan(1);
        await copy.evaluate((button: HTMLButtonElement) => button.click());
        expect(await copied(page)).toHaveLength(1);
        await expect(copy).toBeDisabled();
        await expect(download).toBeDisabled();
        await expect(copy).toHaveAccessibleDescription(
            /The forecast changed.*clipboard may still/,
        );
        await expect(
            page.getByText(/Copied 24 hourly|page was updated/),
        ).toHaveCount(0);

        // A successful read of the rejected stamp still cannot replace it.
        const retry = page.getByRole("button", { name: "Refresh forecast" });
        const same = page.waitForResponse(/plants\/21\/forecast\/\?/);
        held.resolve();
        await (await same).finished();
        await expect(retry).toBeEnabled();
        await expect(copy).toBeDisabled();
        await expect(page.getByText(/page was updated/)).toHaveCount(0);
        forecast = dayForecast(DAY, {
            normalAt: () => 0,
            figureStamp: "bbbbbbbbbbbbbbbb",
        });
        await retry.click();
        await expect(copy).toBeEnabled();
        await expect(page.getByText(/clipboard may still/)).toHaveCount(0);
        expect(await copied(page)).toHaveLength(1);
        await copy.click();
        expect(
            (await copied(page)).map((text) => text.split("\n")[12]),
        ).toEqual(["5.000", "0.000"]);
    },
);

browserTest(
    "Excel and return-hours 409 block both plans through failed refresh and late clipboard completion",
    async ({ page }) => {
        let currentStamp = "6666666666666666";
        const forecastFor = (stamp: string) => {
            const fc = dayForecast(DAY, {
                normalAt: () => 5,
                stoppedAt: () => 0,
                otherAt: () => 5,
                otherAssumption: "outage_over",
                returnHoursAvailable: true,
                figureStamp: stamp,
            });
            fc.forecast_update = {
                state: "updated",
                updated_at: "2026-11-14T08:30:00Z",
            };
            return fc;
        };
        let failForecast = false;
        let forceConflict = false;
        const pending = Promise.withResolvers<void>();
        const { returnHoursCalls } = await setupPage(page, {
            lang: "en",
            forecastBody: async () => {
                if (forceConflict) await pending.promise;
                if (failForecast)
                    return { status: 500, json: { code: "error" } };
                const baseForecast = forecastFor(currentStamp);
                return { json: baseForecast };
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
                        figure_stamp: currentStamp,
                        trial: trialPayload(DAY, choice, "en"),
                    },
                };
            },
            exportHandler: () => ({ status: 409, json: { code: "conflict" } }),
        });

        const toggle = page.getByRole("button", { name: /Try another hour/ });
        await toggle.click();
        await page
            .getByRole("combobox", { name: "Return hour" })
            .selectOption({ label: "11:00" });
        await expect(
            page.getByText("Trial 25.00 MWh · Only you see this."),
        ).toBeVisible();
        await toggle.click();
        await expect(toggle).toHaveAttribute("aria-expanded", "false");

        await toggle.click();
        await expect(
            page.getByRole("button", { name: "Copy trial (24 hours, MWh)" }),
        ).toBeVisible();
        failForecast = true;
        const failedDownloadRefresh = page.waitForResponse(
            (response) => response.status() === 500,
        );
        await page.getByRole("button", { name: "Download Excel" }).click();
        await failedDownloadRefresh;
        const copy = page.getByRole("button", { name: "Copy 24 hours (MWh)" });
        await expect(toggle).toBeDisabled();
        await expect(copy).toBeDisabled();
        await expect(copy).toHaveAccessibleDescription(
            /The forecast changed.*clipboard may still/,
        );
        const callsBeforeReopen = returnHoursCalls.length;
        await toggle.evaluate((button: HTMLButtonElement) => button.click());
        await expect(
            page.getByRole("combobox", { name: "Return hour" }),
        ).toHaveCount(0);
        await expect(
            page.getByRole("button", { name: /Copy trial/ }),
        ).toHaveCount(0);
        expect(returnHoursCalls.length).toBe(callsBeforeReopen);

        failForecast = false;
        currentStamp = "7777777777777777";
        await page.getByRole("button", { name: "Refresh forecast" }).click();
        await expect(
            page.getByText(/The forecast changed. Refresh to continue/),
        ).toHaveCount(0);
        await toggle.click();
        await expect(
            page.getByRole("combobox", { name: "Return hour" }),
        ).toBeVisible();
        await toggle.click();

        await expect(copy).toBeEnabled();
        await delayClipboard(page);
        await copy.click();
        failForecast = true;
        forceConflict = true;
        const failed = page.waitForResponse(
            (response) => response.status() === 500,
        );
        await toggle.click();
        await expect(toggle).toBeDisabled();
        await expect(copy).toHaveAccessibleDescription(
            /The forecast changed.*clipboard may still/,
        );
        await page.evaluate(() =>
            (window as Window & { finish?: () => void }).finish!(),
        );
        await expect(copy).toBeDisabled();
        await expect(page.getByText(/Copied 24 hourly/)).toHaveCount(0);
        pending.resolve();
        await failed;
        await expect(copy).toBeDisabled();
        expect(await copied(page)).toHaveLength(1);
        failForecast = false;
        currentStamp = "8888888888888888";
        await page.getByRole("button", { name: "Refresh forecast" }).click();
        await expect(copy).toBeEnabled();
        await expect(toggle).toBeEnabled();
        await expect(
            page.getByText(/Copied 24 hourly|clipboard may still/),
        ).toHaveCount(0);
    },
);

browserTest(
    "two outages keep latest selections, announce pending, disable copy, and survive out-of-order replies at 390px",
    async ({ page }) => {
        await page.setViewportSize({ width: 390, height: 844 });
        const forecast = dayForecast(DAY, {
            normalAt: () => 5,
            stoppedAt: () => 0,
            otherAt: () => 5,
            otherAssumption: "outage_over",
            returnHoursAvailable: true,
            figureStamp: "8888888888888888",
        });
        const choices = [
            { value: "0", label: "Start of day" },
            ...Array.from({ length: 8 }, (_, idx) => ({
                value: String(idx + 1),
                label: `${String(8 + idx).padStart(2, "0")}:00`,
            })),
        ];
        const twoOutageTrial = (c0: number, c1: number) => {
            const ret0 = c0 === 0 ? 8 : 8 + c0 - 1;
            const ret1 = c1 === 0 ? 8 : 8 + c1 - 1;
            const result = buildResult(DAY, (h) => {
                if (h < 8 || h >= 16) return 0;
                return (h >= ret0 ? 3 : 0) + (h >= ret1 ? 2 : 0);
            });
            return {
                outages: [
                    { label: "Station 1", choice: String(c0) },
                    { label: "Station 2", choice: String(c1) },
                ],
                choices,
                result,
                plan_column: result.intervals
                    .map((row) => row.energy_mwh.toFixed(3))
                    .join("\n"),
            };
        };

        const gates = new Map<string, () => void>();
        const sentReturnAt: string[] = [];
        await setupPage(page, {
            lang: "en",
            forecastBody: () => ({ json: forecast }),
            returnHoursHandler: async (url) => {
                const param =
                    new URL(url).searchParams.get("return_at") ?? "0,0";
                sentReturnAt.push(param);
                if (param === "6,0" || param === "6,4") {
                    await new Promise<void>((resolve) => {
                        gates.set(param, resolve);
                    });
                }
                const [c0, c1] = param.split(",").map(Number);
                return {
                    status: 200,
                    json: {
                        figure_stamp: "8888888888888888",
                        trial: twoOutageTrial(c0 ?? 0, c1 ?? 0),
                    },
                };
            },
        });

        await page.getByRole("button", { name: /Try another hour/ }).click();
        const first = page.getByRole("combobox", {
            name: "Station 1 · Return hour",
        });
        const second = page.getByRole("combobox", {
            name: "Station 2 · Return hour",
        });
        const copyButton = page.getByRole("button", {
            name: "Copy trial (24 hours, MWh)",
        });
        await expect(first).toHaveValue("0");
        await expect(second).toHaveValue("0");
        await expect(copyButton).toBeEnabled();

        // Pick 13:00 (6) for Station 1 while holding 6,0: controls stay at 6,0, loading announced, copy disabled.
        await first.selectOption("6");
        await expect(first).toHaveValue("6");
        await expect(second).toHaveValue("0");
        await expect(page.getByText("Loading hours…")).toBeVisible();
        await expect(copyButton).toBeDisabled();

        await expect(page.getByText(/clipboard may still/i)).toHaveCount(0);
        // Immediately pick 11:00 (4) for Station 2 before 6,0 returns -> sends 6,4 (never 0,4).
        await second.selectOption("4");
        await expect(first).toHaveValue("6");
        await expect(second).toHaveValue("4");
        await expect.poll(() => sentReturnAt).toContain("6,4");
        expect(sentReturnAt).not.toContain("0,4");
        await expect(copyButton).toBeDisabled();

        // Resolve 6,4 FIRST, then 6,0 SECOND (out of order) -> 6,4 stays active and copyable.
        await expect.poll(() => gates.has("6,4")).toBe(true);
        gates.get("6,4")!();
        // Station 1 returns at 13:00 (3h*3 = 9), Station 2 returns at 11:00 (5h*2 = 10) => 19.00 MWh.
        await expect(
            page.getByText("Trial 19.00 MWh · Only you see this."),
        ).toBeVisible();
        await expect(copyButton).toBeEnabled();
        await expect(first).toHaveValue("6");
        await expect(second).toHaveValue("4");

        // Now let the slower earlier 6,0 response arrive -> must NOT clobber 6,4.
        gates.get("6,0")!();
        await page.waitForTimeout(150);
        await expect(first).toHaveValue("6");
        await expect(second).toHaveValue("4");
        await expect(
            page.getByText("Trial 19.00 MWh · Only you see this."),
        ).toBeVisible();

        await copyButton.click();
        const lines = (await copied(page)).at(-1)!.split("\n");
        expect(lines).toHaveLength(24);
        expect(lines[10]).toBe("0.000"); // 10:00: neither back
        expect(lines[11]).toBe("2.000"); // 11:00: Station 2 back
        expect(lines[12]).toBe("2.000"); // 12:00: Station 2 only (NOT 5.000!)
        expect(lines[13]).toBe("5.000"); // 13:00: both back
    },
);

browserTest(
    "holding Copy trial across a forecast poll (pointer or Space) writes nothing until a fresh press",
    async ({ page }) => {
        await page.setViewportSize({ width: 390, height: 844 });
        let stamp = "aaaaaaaaaaaaaaaa";
        await setupPage(page, {
            lang: "en",
            forecastBody: () => ({
                json: dayForecast(DAY, {
                    normalAt: () => 5,
                    stoppedAt: () => 0,
                    otherAt: () => 5,
                    otherAssumption: "outage_over",
                    returnHoursAvailable: true,
                    figureStamp: stamp,
                    dayOutages: [
                        {
                            effect: "grid_limit",
                            grid_limit_mw: 0,
                            starts_at: `${TODAY}T07:00:00Z`,
                            ends_at: null,
                            stations_out: [],
                            available_dc_mw: null,
                        },
                    ],
                }),
            }),
            returnHoursHandler: (url) => {
                const choice = Number(
                    new URL(url).searchParams.get("return_at") ?? "0",
                );
                return {
                    status: 200,
                    json: {
                        figure_stamp: stamp,
                        trial: trialPayload(DAY, choice, "en"),
                    },
                };
            },
        });

        const toggle = page.getByRole("button", { name: /Try another hour/ });
        // 1. Pointer down on Copy trial (11:00, 25.00 MWh) -> poll changes stamp -> pointer up writes nothing.
        await toggle.click();
        await page
            .getByRole("combobox", { name: "Return hour" })
            .selectOption({ label: "11:00" });
        await expect(
            page.getByText("Trial 25.00 MWh · Only you see this."),
        ).toBeVisible();
        const trialCopy = page.getByRole("button", {
            name: "Copy trial (24 hours, MWh)",
        });
        const box = await trialCopy.boundingBox();
        expect(box).not.toBeNull();
        await page.mouse.move(
            box!.x + box!.width / 2,
            box!.y + box!.height / 2,
        );
        await page.mouse.down();
        stamp = "bbbbbbbbbbbbbbbb";
        await page.clock.fastForward(125_000);
        const recordedCopy = page.getByRole("button", {
            name: "Copy 24 hours (MWh)",
        });
        await expect(recordedCopy).toBeVisible();
        await page.mouse.up();
        expect(await copied(page)).toEqual([]);

        // A fresh click on the newly labelled button copies the recorded forecast.
        await recordedCopy.click();
        expect(await copied(page)).toHaveLength(1);
        expect((await copied(page))[0]!.split("\n")[12]).toBe("0.000");

        // 2. Space down on Copy trial -> poll changes stamp -> Space up writes nothing.
        await toggle.click();
        await page
            .getByRole("combobox", { name: "Return hour" })
            .selectOption({ label: "11:00" });
        await expect(
            page.getByText("Trial 25.00 MWh · Only you see this."),
        ).toBeVisible();
        await trialCopy.focus();
        await page.keyboard.down("Space");
        stamp = "cccccccccccccccc";
        await page.clock.fastForward(125_000);
        await expect(recordedCopy).toBeVisible();
        await page.keyboard.up("Space");
        expect(await copied(page)).toHaveLength(1);

        // A fresh Space press on the newly labelled button copies cleanly.
        await recordedCopy.focus();
        await page.keyboard.press("Space");
        expect(await copied(page)).toHaveLength(2);
    },
);

browserTest(
    "delayed 409 from a previous forecast stamp (return-hours or Excel) leaves the newer trial intact",
    async ({ page }) => {
        let stamp = "aaaaaaaaaaaaaaaa";
        let releaseTrialA: (() => void) | null = null;
        let releaseExcelB: (() => void) | null = null;
        const { forecastCalls } = await setupPage(page, {
            lang: "en",
            forecastBody: () => ({
                json: dayForecast(DAY, {
                    normalAt: () => 5,
                    stoppedAt: () => 0,
                    otherAt: () => 5,
                    otherAssumption: "outage_over",
                    returnHoursAvailable: true,
                    figureStamp: stamp,
                    dayOutages: [
                        {
                            effect: "grid_limit",
                            grid_limit_mw: 0,
                            starts_at: `${TODAY}T07:00:00Z`,
                            ends_at: null,
                            stations_out: [],
                            available_dc_mw: null,
                        },
                    ],
                }),
            }),
            returnHoursHandler: async (url) => {
                const parsed = new URL(url);
                const expected = parsed.searchParams.get("expected_stamp");
                const choice = Number(
                    parsed.searchParams.get("return_at") ?? "0",
                );
                if (expected === "aaaaaaaaaaaaaaaa" && choice === 6) {
                    await new Promise<void>((resolve) => {
                        releaseTrialA = resolve;
                    });
                    return { status: 409, json: { code: "conflict" } };
                }
                return {
                    status: 200,
                    json: {
                        figure_stamp: stamp,
                        trial: trialPayload(DAY, choice, "en"),
                    },
                };
            },
            exportHandler: async (url) => {
                const expected = new URL(url).searchParams.get(
                    "expected_stamp",
                );
                if (expected === "bbbbbbbbbbbbbbbb") {
                    await new Promise<void>((resolve) => {
                        releaseExcelB = resolve;
                    });
                    return { status: 409, json: { code: "conflict" } };
                }
                return { status: 409, json: { code: "conflict" } };
            },
        });

        const toggle = page.getByRole("button", { name: /Try another hour/ });
        // Part 1: Hold stamp A's 13:00 return-hours request -> poll installs B -> open B & pick 11:00.
        await toggle.click();
        await page
            .getByRole("combobox", { name: "Return hour" })
            .selectOption({ label: "13:00" });
        await expect.poll(() => releaseTrialA !== null).toBe(true);

        stamp = "bbbbbbbbbbbbbbbb";
        await page.clock.fastForward(125_000);
        await expect(toggle).toHaveAttribute("aria-expanded", "false");
        await toggle.click();
        const select = page.getByRole("combobox", { name: "Return hour" });
        await select.selectOption({ label: "11:00" });
        await expect(
            page.getByText("Trial 25.00 MWh · Only you see this."),
        ).toBeVisible();
        const callsBeforeTrial409 = forecastCalls.length;

        // Release stamp A's 409 -> B stays open at 11:00 with 25.00 MWh, zero extra forecast reads, copy intact.
        releaseTrialA!();
        await page.waitForTimeout(150);
        await expect(toggle).toHaveAttribute("aria-expanded", "true");
        await expect(select).toHaveValue("4");
        await expect(
            page.getByText("Trial 25.00 MWh · Only you see this."),
        ).toBeVisible();
        await expect(
            page.getByText(/The forecast changed. Refresh to continue/),
        ).toHaveCount(0);
        expect(forecastCalls.length).toBe(callsBeforeTrial409);
        await page
            .getByRole("button", { name: "Copy trial (24 hours, MWh)" })
            .click();
        expect((await copied(page)).at(-1)!.split("\n")[11]).toBe("5.000");

        // Part 2: Hold stamp B's Excel download -> poll installs C (25s later, before 60s timeout) -> open C & pick 11:00.
        await page.clock.fastForward(100_000);
        await page.getByRole("button", { name: "Download Excel" }).click();
        await expect.poll(() => releaseExcelB !== null).toBe(true);

        stamp = "cccccccccccccccc";
        await page.clock.fastForward(25_000);
        await expect(toggle).toHaveAttribute("aria-expanded", "false");
        await toggle.click();
        await page
            .getByRole("combobox", { name: "Return hour" })
            .selectOption({ label: "11:00" });
        await expect(
            page.getByText("Trial 25.00 MWh · Only you see this."),
        ).toBeVisible();
        const callsBeforeExcel409 = forecastCalls.length;

        // Release stamp B's Excel 409 -> C stays open at 11:00 with 25.00 MWh, no conflict notice, no extra read.
        releaseExcelB!();
        await page.waitForTimeout(150);
        await expect(toggle).toHaveAttribute("aria-expanded", "true");
        await expect(
            page.getByRole("combobox", { name: "Return hour" }),
        ).toHaveValue("4");
        await expect(
            page.getByText("Trial 25.00 MWh · Only you see this."),
        ).toBeVisible();
        await expect(page.getByRole("main").getByRole("alert")).toHaveCount(0);
        expect(forecastCalls.length).toBe(callsBeforeExcel409);
        await page
            .getByRole("button", { name: "Copy trial (24 hours, MWh)" })
            .click();
        expect((await copied(page)).at(-1)!.split("\n")[11]).toBe("5.000");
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
            ...[25, 0].map((grid_limit_mw) => ({
                effect: "grid_limit" as const,
                grid_limit_mw,
                starts_at: `${DAY}T07:00:00Z`,
                ends_at: `${DAY}T10:00:00Z`,
                stations_out: [],
                available_dc_mw: null,
            })),
            ...Array.from({ length: 4 }, (_, i) => ({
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
        ).toHaveCount(11);
        await expect(
            page.getByText(/Şebeke sınırı 25\s*MW AC: yarın 10:00–13:00/),
        ).toBeVisible();
        await expect(
            page.getByText("Veriş yok: yarın 10:00–13:00"),
        ).toBeVisible();
        await expect(page.getByText(/TPYS’de talimat/)).toBeVisible();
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

test("a low-price stop is expected until its day is over", () => {
    const line = (date: string) =>
        formatDayOutageLines(
            [
                {
                    effect: "plant_stopped",
                    starts_at: `${date}T09:00:00+03:00`,
                    ends_at: `${date}T12:00:00+03:00`,
                    stations_out: [],
                    available_dc_mw: null,
                    low_price: true,
                },
            ],
            ((key: string) => key) as never,
            {
                date,
                timezone: "Europe/Istanbul",
                today: TODAY,
                planOpen: false,
                units: ws.licensed100MwUnits,
                locale: "en",
                format: {} as never,
            },
        );
    expect([YESTERDAY, TODAY, DAY].map(line)).toEqual([
        ["dayOutageLowPrice: dayYesterdayWord 09:00–12:00"],
        ["dayOutageLowPriceAhead: dayTodayWord 09:00–12:00"],
        ["dayOutageLowPriceAhead: dayTomorrowWord 09:00–12:00"],
    ]);
});

test("formatDayOutageLines keeps empty input empty", () => {
    expect(
        formatDayOutageLines([], ((k: string) => k) as never, {
            date: DAY,
            timezone: "Europe/Istanbul",
            today: DAY,
            planOpen: true,
            units: ws.licensed100MwUnits,
            locale: "en",
            format: {} as never,
        }),
    ).toEqual([]);
});

browserTest(
    "a trial with a missing quarter cannot copy a complete server column",
    async ({ page }) => {
        const forecast = dayForecast(DAY, {
            normalAt: () => 5,
            stoppedAt: () => 0,
            otherAt: () => 5,
            otherAssumption: "outage_over",
            returnHoursAvailable: true,
        });
        const trial = trialPayload(DAY, 0, "en");
        const result = buildResult(DAY, () => 1.25, 15);
        result.intervals.splice(13 * 4 + 1, 1);
        trial.result = result;
        await setupPage(page, {
            lang: "en",
            forecastBody: () => ({ json: forecast }),
            returnHoursHandler: () => ({ status: 200, json: { trial } }),
        });
        await page.getByRole("button", { name: /Try another hour/ }).click();
        await expect(
            page.getByRole("combobox", { name: "Return hour" }),
        ).toBeVisible();
        const btn = page.getByRole("button", {
            name: "Copy trial (24 hours, MWh)",
        });
        await expect(btn).toBeDisabled();
        await expect(btn).toHaveAccessibleDescription(/13:00–14:00/);
        await page
            .getByRole("link", { name: "Go to missing hour" })
            .press("Enter");
        await expect(page.locator("td:focus")).toContainText("—");
        expect(
            await page
                .locator("td:focus")
                .evaluate(
                    (cell: HTMLTableCellElement) =>
                        cell.closest("table")!.tHead!.rows[0]!.cells[
                            cell.cellIndex
                        ]!.textContent,
                ),
        ).toBe("13:00");
        expect(await copied(page)).toEqual([]);
    },
);

browserTest(
    "only one clipboard write survives a trial switch and returning cannot restore feedback",
    async ({ page }) => {
        const forecast = dayForecast(DAY, {
            normalAt: () => 5,
            stoppedAt: () => 0,
            otherAt: () => 5,
            otherAssumption: "outage_over",
            returnHoursAvailable: true,
        });
        await setupPage(page, {
            lang: "en",
            forecastBody: () => ({ json: forecast }),
            returnHoursHandler: () => ({
                status: 200,
                json: { trial: trialPayload(DAY, 0, "en") },
            }),
        });
        await delayClipboard(page, "prior");
        const base = page.getByRole("button", { name: "Copy 24 hours (MWh)" });
        await base.evaluate((node: HTMLButtonElement) => {
            node.click();
            node.click();
        });
        expect(await copied(page)).toHaveLength(2);
        await expect(base).toBeDisabled();
        const toggle = page.getByRole("button", { name: /Try another hour/ });
        await toggle.click();
        await expect(
            page.getByRole("combobox", { name: "Return hour" }),
        ).toBeVisible();
        await expect(
            page.getByRole("button", { name: /Copy trial/ }),
        ).toBeDisabled();
        await toggle.click();
        await page.evaluate(() =>
            (window as Window & { finish?: () => void }).finish!(),
        );
        await expect(base).toBeEnabled();
        await expect(page.getByText(/Copied 24 hourly/)).toHaveCount(0);
    },
);

browserTest(
    "a failed trial keeps its disabled trial label until closed",
    async ({ page }) => {
        const forecast = dayForecast(DAY, {
            normalAt: () => 5,
            otherAt: () => 5,
            otherAssumption: "outage_over",
            returnHoursAvailable: true,
        });
        await setupPage(page, {
            lang: "en",
            forecastBody: () => ({ json: forecast }),
            returnHoursHandler: () => ({ status: 503, json: {} }),
        });
        await page.getByRole("button", { name: /Try another hour/ }).click();
        await expect(
            page.getByText(/Could not load return hours/),
        ).toBeVisible();
        await expect(
            page.getByRole("button", { name: /Copy trial/ }),
        ).toBeDisabled();
    },
);
browserTest(
    "manual forecast identity resets trial even with an unchanged stamp",
    async ({ page }) => {
        const forecast = dayForecast(DAY, {
            normalAt: () => 5,
            otherAt: () => 5,
            otherAssumption: "outage_over",
            returnHoursAvailable: true,
        });
        forecast.selection = {
            mode: "manual",
            rule: null,
            forecast_id: 1,
            options: [],
        };
        const excel = Promise.withResolvers<void>();
        const requested = Promise.withResolvers<void>();
        const { forecastCalls } = await setupPage(page, {
            exportHandler: async () => {
                requested.resolve();
                await excel.promise;
                return { status: 409, json: { code: "conflict" } };
            },
            lang: "en",
            forecastBody: () => ({ json: forecast }),
            returnHoursHandler: () => ({
                status: 200,
                json: { trial: trialPayload(DAY, 0, "en") },
            }),
        });
        const toggle = page.getByRole("button", { name: /Try another hour/ });
        await toggle.click();
        await expect(
            page.getByRole("button", { name: /Copy trial/ }),
        ).toBeEnabled();
        await page.clock.fastForward(100_000);
        await page.getByRole("button", { name: "Download Excel" }).click();
        await requested.promise;
        forecast.selection.forecast_id = 2;
        await page.clock.fastForward(25_000);
        await expect(toggle).toHaveAttribute("aria-expanded", "false");
        const count = forecastCalls.length;
        const response = page.waitForResponse(
            (response) => response.status() === 409,
        );
        excel.resolve();
        await (await response).finished();
        const copy = page.getByRole("button", { name: "Copy 24 hours (MWh)" });
        await copy.click();
        await expect(page.getByText(/Copied 24 hourly/)).toBeVisible();
        await expect(page.getByText(/The forecast changed/)).toHaveCount(0);
        expect(forecastCalls).toHaveLength(count);
    },
);
browserTest(
    "a missing trial quarter remains visible above a full base bar",
    async ({ page }) => {
        const forecast = dayForecast(DAY, {
            normalAt: () => 5,
            otherAt: () => 5,
            otherAssumption: "outage_over",
            returnHoursAvailable: true,
        });
        forecast.result = buildResult(DAY, () => 1, 15);
        const trial = trialPayload(DAY, 0, "en");
        const result = buildResult(DAY, () => 1, 15);
        result.intervals.splice(13 * 4 + 1, 1);
        trial.result = result;
        await setupPage(page, {
            lang: "en",
            forecastBody: () => ({ json: forecast }),
            returnHoursHandler: () => ({ status: 200, json: { trial } }),
        });
        await page.getByRole("button", { name: /Try another hour/ }).click();
        const gap = page.locator(".chart-column.missing");
        await expect(gap).toHaveCount(1);
        expect(
            await gap.evaluate(
                (e) => getComputedStyle(e, "::after").backgroundImage,
            ),
        ).toContain("repeating-linear-gradient");
    },
);

browserTest(
    "an unavailable trial without a conflict leaves the base copy eligible",
    async ({ page }) => {
        const forecast = dayForecast(DAY, {
            normalAt: () => 5,
            otherAt: () => 5,
            otherAssumption: "outage_over",
            returnHoursAvailable: true,
        });
        await setupPage(page, {
            lang: "en",
            forecastBody: () => ({ json: forecast }),
            returnHoursHandler: () => ({
                status: 200,
                json: { figure_stamp: forecast.figure_stamp, trial: null },
            }),
        });
        await page.getByRole("button", { name: /Try another hour/ }).click();
        await expect(
            page.getByText(/Return hours are unavailable/),
        ).toBeVisible();
        await expect(page.getByText(/The forecast changed/)).toHaveCount(0);
        await page.getByRole("button", { name: "Copy 24 hours (MWh)" }).click();
        expect((await copied(page))[0]!.split("\n")[12]).toBe("5.000");
    },
);

browserTest(
    "a delayed base write cannot report success after Excel rejects its stamp",
    async ({ page }) => {
        await page.setViewportSize({ width: 390, height: 844 });
        const forecast = dayForecast(DAY, { normalAt: () => 5 });
        await setupPage(page, {
            lang: "tr",
            forecastBody: () => ({ json: forecast }),
            exportHandler: () => ({ status: 409, json: { code: "conflict" } }),
        });
        await delayClipboard(page);
        const copy = page.getByRole("button", {
            name: "24 saati kopyala (MWh)",
        });
        await copy.click();
        await page.getByRole("button", { name: "Excel indir" }).click();
        await expect(copy).toHaveAccessibleDescription(
            /Tahmin değişti.*Panoda önceki plan kalmış olabilir/,
        );
        await page.evaluate(() =>
            (window as Window & { finish?: () => void }).finish!(),
        );
        await expect(copy).toBeDisabled();
        await expect(page.getByText(/24 saatlik değer kopyalandı/)).toHaveCount(
            0,
        );
        expect(await copied(page)).toHaveLength(1);
    },
);

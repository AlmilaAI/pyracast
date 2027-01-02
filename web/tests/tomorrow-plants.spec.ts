import type { Route } from "@playwright/test";
import type { components } from "../src/lib/schema";
import { errorBody } from "./support/errors";
import { publishedForecast } from "./support/forecast-series";
import { expect, test, type Page } from "./support/test";
import { downloadedPairs, downloadedRows } from "./support/workbook";
import {
    answer,
    mockApi,
    paged,
    plant,
    reasonFor,
    region,
    sessionIdentity,
    unlicensed800KwUnits,
    type Mock,
    tenantRow,
} from "./support/workspace";

type Schemas = components["schemas"];
type Forecast = Mock<Schemas["PlantForecastOutput"]>;
type Site = Mock<Schemas["SiteOutput"]>;
type Result = NonNullable<Forecast["result"]>;

const TOMORROW = "2026-11-11";
const BEAT_MS = 30_000;
const SETTLED_BEAT_MS = 120_000;
const FILE = "Tomorrow, all plants (Excel)";

function site(id: number, name: string, change: Partial<Site> = {}): Site {
    return {
        ...region,
        id,
        plant: { ...plant, id: id + 10, name },
        reminder: null,
        attention: null,
        edit_blocked_reason: null,
        ...change,
    };
}

function result(energies: (number | null)[]): Result {
    const start = Date.parse(`${TOMORROW}T06:00:00Z`);
    const at = (hour: number) =>
        new Date(start + hour * 3_600_000).toISOString();
    const complete = energies.every((energy) => energy !== null);
    return {
        complete,
        energy_mwh: complete
            ? energies.reduce<number>((sum, value) => sum + (value ?? 0), 0)
            : null,
        resolution_minutes: 60,
        intervals: energies.map((energy, hour) => ({
            start: at(hour),
            end: at(hour + 1),
            mean_power_mw: energy,
            energy_mwh: energy,
        })),
    };
}

function forecast(
    energies: (number | null)[],
    change: Partial<Forecast> = {},
): Forecast {
    return { ...publishedForecast(60), result: result(energies), ...change };
}

const waiting = (...reasons: Schemas["ForecastReasonOutput"][]): Forecast => ({
    ...publishedForecast(60),
    freshness: "missing",
    issue: null,
    selection: null,
    result: null,
    forecast_reasons: reasons,
});

const update = (
    state: Schemas["ForecastUpdateOutputStateEnum"],
    updated_at: string | null = null,
    late = false,
) => ({
    forecast_update: {
        state,
        updated_at,
        late,
    },
});

type Reply = Forecast | Promise<Forecast> | number | "offline";

/** Serves the list and answers each plant from `replies`, which a scenario changes as it goes. */
async function serve(
    page: Page,
    sites: Site[],
    replies: Map<number, Reply>,
    language: "en" | "tr" = "en",
    dates = new Map<number, string>(),
) {
    const account = await mockApi(page);
    const listed = { sites };
    const reads: number[] = [];
    const busy = { now: 0, most: 0 };
    await page.route("**/api/session/", (route) =>
        route.fulfill({
            json: { ...sessionIdentity(account.current), language },
        }),
    );
    await page.route("**/api/tenants/1/sites/", (route) =>
        route.fulfill({
            json: answer("PaginatedSiteOutputList", paged(listed.sites)),
        }),
    );
    await page.route("**/api/**/forecast/?**", async (route: Route) => {
        const url = new URL(route.request().url());
        const id = Number(/regions\/(\d+)\//.exec(url.pathname)![1]);
        expect(url.searchParams.get("date")).toBe(dates.get(id) ?? TOMORROW);
        reads.push(id);
        busy.most = Math.max(busy.most, ++busy.now);
        const reply = (await replies.get(id)) ?? 404;
        if (reply === "offline") await route.abort("internetdisconnected");
        else if (typeof reply === "number")
            await route.fulfill({
                status: reply,
                json: errorBody(
                    reply === 429 ? "throttled" : "not_found",
                    "Not now.",
                ),
            });
        else await route.fulfill({ json: reply });
        busy.now--;
    });
    return { listed, reads, busy };
}

const line = (page: Page, name: string) =>
    page
        .locator(".plant-row", { hasText: name })
        .locator(".plant-row-tomorrow");

test("the row of one plant says tomorrow's total, the recorded stop included, and opens on the same figure", async ({
    page,
}) => {
    const planned = forecast([10, 12.345, 3], {
        outage_scenario: {
            evaluated_at: "2026-11-10T06:10:00Z",
            status: "planned",
            incident_revision_ids: [1],
            incidents: [],
            result: result([10, 0, 3]),
        },
    });
    const { reads } = await serve(
        page,
        [site(11, "East")],
        new Map([[11, planned]]),
    );
    await page.goto("/app/w/1/");
    await expect(line(page, "East")).toHaveText("Tomorrow 13.00 MWh · 09:15");
    await expect(page.getByRole("button", { name: FILE })).toHaveCount(0);
    expect(reads).toEqual([11]);
    await page.locator(".plant-row").click();
    await expect(page.locator(".day-total strong").first()).toHaveText(
        "13.000\u00a0MWh",
    );
});

test("eight plants are read one after the other, and a gap keeps its column in the file while the sum stays empty", async ({
    page,
}) => {
    const names = [
        "Hisar",
        "Göl",
        "Çam",
        "Ada",
        "Bağ",
        "Dere",
        "Ekin",
        "Fidan",
    ];
    const sites = names.map((name, index) => site(11 + index, name));
    sites[4] = site(15, "Bağ", {
        plant: {
            ...plant,
            id: 25,
            name: "Bağ",
            display_units: unlicensed800KwUnits,
        },
    });
    const replies = new Map<number, Reply>(
        sites.map(({ id }) => [id!, forecast([1, 2.5])]),
    );
    replies.set(
        13,
        forecast([1, 2.5], update("updating", "2026-11-10T06:20:00Z", true)),
    );
    replies.set(14, waiting(reasonFor("gathering_history")));
    replies.set(15, forecast([0.1204, 0.25]));
    replies.set(18, 503);
    const { reads, busy, listed } = await serve(page, sites, replies);
    await page.goto("/app/w/1/");
    await expect(line(page, "Fidan")).toHaveText(
        "Tomorrow's forecast cannot be read right now.",
    );
    expect(reads).toEqual([11, 12, 13, 14, 15, 16, 17, 18]);
    expect(busy.most).toBe(1);
    await expect(line(page, "Hisar")).toHaveText("Tomorrow 3.50 MWh · 09:15");
    await expect(line(page, "Çam")).toHaveText(
        "Tomorrow 3.50 MWh · 09:20 · Updating",
    );
    await expect(line(page, "Ada")).toHaveText(
        "No forecast for tomorrow. Forecasting starts once 7 days of output are available.",
    );
    await expect(line(page, "Bağ")).toHaveText("Tomorrow 370 kWh · 09:15");

    const saved = async () => {
        const download = page.waitForEvent("download");
        await page.getByRole("button", { name: FILE }).click();
        return download;
    };
    const first = await saved();
    expect(first.suggestedFilename()).toBe(
        "pyracast-w1-sunfield-energy-2026-11-11-all-plants.xlsx",
    );
    const gap = "No forecast";
    const failed = "Could not be read";
    expect(await downloadedRows(first)).toEqual([
        [
            "Date",
            "Start",
            "End",
            ...[
                "Ada · no forecast",
                "Bağ",
                "Çam · previous forecast",
                "Dere",
                "Ekin",
                "Fidan · unreadable",
                "Göl",
                "Hisar",
            ].map((name) => `${name} (MWh)`),
            "Total · includes a previous forecast (MWh)",
        ],
        [
            "6/8 plants · 1 previous forecast · 1 without a forecast · 1 unreadable · No portfolio total",
            null,
            null,
            null,
            null,
            null,
            null,
            null,
            null,
            null,
            null,
            null,
        ],
        [
            "2026-11-11",
            "09:00",
            "10:00",
            gap,
            0.12,
            1,
            1,
            1,
            failed,
            1,
            1,
            null,
        ],
        [
            "2026-11-11",
            "10:00",
            "11:00",
            gap,
            0.25,
            2.5,
            2.5,
            2.5,
            failed,
            2.5,
            2.5,
            null,
        ],
    ]);

    await page.getByRole("searchbox", { name: "Search plants" }).fill("Göl");
    await expect(page.locator(".plant-row")).toHaveCount(1);
    const filteredHeader = (await downloadedRows(await saved()))[0];
    expect(filteredHeader).toContain("Çam · previous forecast (MWh)");
    expect(filteredHeader?.at(-1)).toBe(
        "Total · includes a previous forecast (MWh)",
    );
    expect(filteredHeader).toHaveLength(12);
    await page.getByRole("searchbox", { name: "Search plants" }).fill("");
    expect(reads).toHaveLength(8);

    replies.set(
        13,
        forecast([2, 2.5], update("updated", "2026-11-10T12:00:00Z")),
    );
    replies.set(18, forecast([1, 2.5]));
    listed.sites = sites.filter(({ id }) => id !== 14);
    await page.clock.fastForward(SETTLED_BEAT_MS);
    await expect(line(page, "Fidan")).toHaveText("Tomorrow 3.50 MWh · 09:15");
    await expect(line(page, "Çam")).toHaveText("Tomorrow 4.50 MWh · 15:00");
    expect(reads.slice(8)).toEqual([13, 18]);
    await expect(page.locator(".plant-row")).toHaveCount(7);
    const second = await saved();
    const rows = await downloadedRows(second);
    expect(rows.map((row) => row.at(-1))).toEqual([
        "Total (MWh)",
        null,
        7.12,
        15.25,
    ]);
    expect(await downloadedPairs(second, "About")).toHaveProperty(
        "All plants total (MWh)",
    );

    replies.set(18, 503);
    await page.clock.fastForward(3 * SETTLED_BEAT_MS);
    await expect(line(page, "Fidan")).toContainText("Could not refresh.");
    const afterFailedReread = await saved();
    const failedRows = await downloadedRows(afterFailedReread);
    expect(failedRows[0]).toContain("Fidan · previous forecast (MWh)");
    expect(failedRows[0]?.at(-1)).toBe(
        "Total · includes a previous forecast (MWh)",
    );
    expect(await downloadedPairs(afterFailedReread, "About")).toHaveProperty(
        "All plants total · includes a previous forecast (MWh)",
    );
});

test("the rate limit holds the other plants back until the list is next read", async ({
    page,
}) => {
    const sites = [site(11, "East"), site(12, "West"), site(13, "North")];
    const replies = new Map<number, Reply>([
        [11, forecast([1])],
        [12, 429],
        [13, forecast([3])],
    ]);
    const { reads } = await serve(page, sites, replies);
    await page.goto("/app/w/1/");
    await expect(line(page, "West")).toHaveText(
        "Tomorrow's forecast cannot be read right now.",
    );
    await expect(line(page, "North")).toHaveText(
        "Loading tomorrow's forecast…",
    );
    await expect(page.getByRole("button", { name: FILE })).toBeDisabled();
    expect(reads).toEqual([11, 12]);
    replies.set(12, forecast([2]));
    await page.clock.fastForward(BEAT_MS);
    await expect(line(page, "West")).toContainText("Tomorrow 2.00 MWh");
    await expect(line(page, "North")).toContainText("Tomorrow 3.00 MWh");
    expect(reads).toEqual([11, 12, 13, 12]);
    await expect(page.getByRole("button", { name: FILE })).toBeEnabled();
});

test("a plant new in the list waits for the read that is under way", async ({
    page,
}) => {
    const updating = forecast([1], update("updating"));
    const replies = new Map<number, Reply>([
        [11, updating],
        [12, forecast([2])],
    ]);
    const { listed, reads, busy } = await serve(
        page,
        [site(11, "East")],
        replies,
    );
    await page.goto("/app/w/1/");
    await expect(line(page, "East")).toContainText("Tomorrow 1.00 MWh");
    const { promise: slow, resolve: release } =
        Promise.withResolvers<Forecast>();
    replies.set(11, slow);
    await page.clock.fastForward(BEAT_MS);
    await expect.poll(() => reads).toEqual([11, 11]);
    listed.sites = [site(11, "East"), site(12, "West")];
    await page.clock.fastForward(BEAT_MS);
    await expect(line(page, "West")).toHaveText("Loading tomorrow's forecast…");
    release(forecast([3]));
    await expect(line(page, "West")).toContainText("Tomorrow 2.00 MWh");
    await expect(line(page, "East")).toContainText("Tomorrow 3.00 MWh");
    expect(busy.most).toBe(1);
});

test("a file saved just after midnight carries the day of its figures", async ({
    page,
}) => {
    await serve(
        page,
        [site(11, "East"), site(12, "West")],
        new Map<number, Reply>([
            [11, forecast([1])],
            [12, forecast([2])],
        ]),
    );
    await page.goto("/app/w/1/");
    await expect(page.getByRole("button", { name: FILE })).toBeEnabled();
    await page.clock.setSystemTime("2026-11-10T21:00:05Z");
    const download = page.waitForEvent("download");
    await page.getByRole("button", { name: FILE }).click();
    expect((await download).suggestedFilename()).toBe(
        `pyracast-w1-sunfield-energy-${TOMORROW}-all-plants.xlsx`,
    );
    // Offline the list moves to the next day, of which nothing is read: no file mixes the two days.
    await page.route(
        (url) => url.searchParams.get("date") === "2026-11-12",
        () => {},
    );
    await page.context().setOffline(true);
    await expect(page.getByRole("button", { name: FILE })).toBeDisabled();
});

test("while the plant list cannot be read the file marks what it can no longer wait for", async ({
    page,
}) => {
    await serve(
        page,
        [site(11, "East"), site(12, "West")],
        new Map<number, Reply>([
            [11, forecast([1])],
            [12, forecast([2], update("updating"))],
        ]),
    );
    await page.goto("/app/w/1/");
    const button = page.getByRole("button", { name: FILE });
    await expect(button).toBeDisabled();
    await page.route("**/api/tenants/1/sites/", (route) =>
        route.fulfill({
            status: 503,
            json: errorBody("not_found", "Not now."),
        }),
    );
    await page.clock.runFor(2 * BEAT_MS);
    await expect(button).toBeEnabled();
    const download = page.waitForEvent("download");
    await button.click();
    expect((await downloadedRows(await download))[0]).toContain(
        "West · previous forecast (MWh)",
    );
});

test("without a line the last figure stays with its age, and an answer over five minutes old is read again", async ({
    page,
}) => {
    const replies = new Map<number, Reply>([[11, forecast([1])]]);
    const { reads } = await serve(page, [site(11, "East")], replies, "tr");
    await page.goto("/app/w/1/");
    await expect(line(page, "East")).toHaveText("Yarın 1,00 MWh · 09:15");
    const list = page.waitForResponse("**/api/tenants/1/sites/");
    await page.clock.fastForward(4 * BEAT_MS);
    await list;
    await expect(line(page, "East")).toHaveText("Yarın 1,00 MWh · 09:15");
    expect(reads).toEqual([11]);
    replies.set(11, "offline");
    await page.clock.fastForward(8 * BEAT_MS);
    await expect(line(page, "East")).toHaveText(
        /^Yarın 1,00\sMWh · 09:15 Yenilenemedi\. Son yükleme: \d\d:\d\d\.$/,
    );
    replies.set(11, forecast([2]));
    await page.clock.fastForward(SETTLED_BEAT_MS);
    await expect(line(page, "East")).toHaveText("Yarın 2,00 MWh · 09:15");
});

for (const [language, role, sentence] of [
    [
        "en",
        "admin",
        "Tomorrow 1.00 MWh · from 9 days of production · 09:15 · Upload hourly production for at least the last 14 days (ideally 3 weeks).",
    ],
    [
        "tr",
        "viewer",
        "Yarın 1,00 MWh · 9 günlük üretimle · 09:15 · Çalışma alanı yöneticisinin en az son 14 günün saatlik üretimini yüklemesi gerekiyor (önerimiz 3 hafta).",
    ],
] as const)
    test(`the plant list asks for a longer file until one is on its way (${role}, ${language})`, async ({
        page,
    }) => {
        const short = {
            provisional_record_days: 9,
            production_by_upload: true,
        };
        await serve(
            page,
            [site(11, "Short"), site(12, "Sent")],
            new Map<number, Reply>([
                [11, forecast([1], short)],
                [12, forecast([1], { ...short, has_confirmed_file: true })],
            ]),
            language,
        );
        await page.route("**/api/tenants/", (route) =>
            route.fulfill({
                json: paged([
                    tenantRow({ id: 1, name: "Sunfield Energy", role }),
                ]),
            }),
        );
        await page.goto("/app/w/1/");
        await expect(line(page, "Short")).toHaveText(sentence);
        await expect(line(page, "Sent")).toHaveText(/ · 09:15$/);
    });

test("an old, a failed, an incomplete and a young plant's forecast say so in the words of the Forecast page", async ({
    page,
}) => {
    const sites = [
        site(11, "Old", {}),
        site(12, "Failed"),
        site(13, "Gap"),
        site(14, "Unknown"),
        site(15, "Stopped", { status: "suspended", attention: "suspended" }),
        site(16, "Young"),
    ];
    const { reads } = await serve(
        page,
        sites,
        new Map<number, Reply>([
            [11, forecast([1], { freshness: "stale" })],
            [12, forecast([1], update("failed"))],
            [13, forecast([1, null])],
            [14, { ...waiting(), readings_unavailable: true }],
            [16, forecast([1], { provisional_record_days: 9 })],
        ]),
    );
    await page.goto("/app/w/1/");
    await expect(line(page, "Unknown")).toHaveText(
        "No forecast for tomorrow. Loading the forecast status; this page refreshes itself.",
    );
    await expect(line(page, "Old")).toHaveText(
        "Tomorrow 1.00 MWh · 09:15 · Showing the previous forecast; it updates by itself once the new one is ready.",
    );
    await expect(line(page, "Failed")).toHaveText(
        "Tomorrow 1.00 MWh · The update was not completed; showing the 09:00 forecast.",
    );
    await expect(line(page, "Gap")).toHaveText(
        "Tomorrow's forecast lacks some hours. · 09:15",
    );
    await expect(line(page, "Young")).toHaveText(
        "Tomorrow 1.00 MWh · from 9 days of production · 09:15",
    );
    await expect(line(page, "Stopped")).toHaveCount(0);
    expect(reads).toEqual([11, 12, 13, 14, 16]);
    const download = page.waitForEvent("download");
    await page.getByRole("button", { name: FILE }).click();
    expect(await downloadedRows(await download)).toEqual([
        [
            "Date",
            "Start",
            "End",
            "Failed · previous forecast (MWh)",
            "Gap · incomplete (MWh)",
            "Old · previous forecast (MWh)",
            "Stopped · no forecast (MWh)",
            "Unknown · no forecast (MWh)",
            "Young · from 9 days of production (MWh)",
            "Total · includes a previous forecast (MWh)",
        ],
        [
            "4/6 plants · 2 previous forecasts · 1 incomplete · 2 without a forecast · No portfolio total",
            null,
            null,
            null,
            null,
            null,
            null,
            null,
            null,
            null,
        ],
        [
            "2026-11-11",
            "09:00",
            "10:00",
            1,
            1,
            1,
            "No forecast",
            "No forecast",
            1,
            null,
        ],
        [
            "2026-11-11",
            "10:00",
            "11:00",
            "No forecast",
            "No forecast",
            "No forecast",
            "No forecast",
            "No forecast",
            "No forecast",
            null,
        ],
    ]);
});

test("a change on a plant's page has the figures of the other plants read again", async ({
    page,
}) => {
    const replies = new Map<number, Reply>([
        [11, forecast([1])],
        [12, forecast([2])],
        [13, forecast([3])],
    ]);
    const { listed, reads } = await serve(
        page,
        [site(11, "East"), site(12, "West"), site(13, "North")],
        replies,
    );
    const held = Promise.withResolvers<Forecast>();
    await page.route("**/api/tenants/1/regions/11/", (route) => {
        listed.sites = listed.sites.filter(({ id }) => id !== 11);
        replies.set(12, forecast([4]));
        replies.set(13, held.promise);
        return route.fulfill({ status: 204 });
    });
    await page.goto("/app/w/1/");
    await expect(line(page, "North")).toHaveText("Tomorrow 3.00 MWh · 09:15");
    await expect(page.getByRole("button", { name: FILE })).toBeEnabled();
    await page.locator(".plant-row", { hasText: "East" }).click();
    await page.getByRole("button", { name: "Settings", exact: true }).click();
    await page
        .getByRole("button", { name: "Technical details", exact: true })
        .click();
    await page
        .getByRole("button", { name: "Delete plant", exact: true })
        .click();
    await page
        .getByRole("region", { name: "Delete East?" })
        .getByRole("button", { name: "Delete" })
        .click();
    await expect(line(page, "West")).toHaveText("Tomorrow 4.00 MWh · 09:15");
    await expect(page.getByRole("button", { name: FILE })).toBeDisabled();
    await expect(
        page.getByText(
            "Updating the forecast; Excel opens once the new figure is ready.",
        ),
    ).toHaveCount(0);
    held.resolve(forecast([5]));
    await expect(line(page, "North")).toHaveText("Tomorrow 5.00 MWh · 09:15");
    await expect(page.getByRole("button", { name: FILE })).toBeEnabled();
    expect(reads.filter((id) => id === 12)).toHaveLength(2);
    expect(reads.filter((id) => id === 13)).toHaveLength(2);
});

test("without any forecast there is no file to offer", async ({ page }) => {
    await serve(
        page,
        [site(11, "East"), site(12, "West")],
        new Map<number, Reply>([
            [11, waiting()],
            [12, waiting()],
        ]),
    );
    await page.goto("/app/w/1/");
    await expect(line(page, "West")).toHaveText("No forecast for tomorrow.");
    await expect(page.getByRole("button", { name: FILE })).toHaveCount(0);
});

test("the plants stand on the page before the code of the download has arrived", async ({
    page,
}) => {
    await serve(
        page,
        [site(11, "East"), site(12, "West")],
        new Map<number, Reply>([
            [11, forecast([4])],
            [12, forecast([2])],
        ]),
    );
    const released = Promise.withResolvers<void>();
    let held = false;
    await page.route("**/_next/static/**/*.js", async (route) => {
        const response = await route.fetch();
        const body = await response.text();
        if (body.includes("portfolio-file")) {
            held = true;
            await released.promise;
        }
        await route.fulfill({ response, body });
    });
    await page.goto("/app/w/1/");
    await expect(
        page.getByRole("heading", { name: "Plants", level: 1 }),
    ).toBeVisible();
    await expect(line(page, "East")).toContainText("4.00 MWh");
    await expect(line(page, "West")).toContainText("2.00 MWh");
    expect(held).toBe(true);
    await expect(page.getByRole("button", { name: FILE })).toHaveCount(0);
    released.resolve();
    await expect(page.getByRole("button", { name: FILE })).toBeEnabled();
});

test("all-plants tomorrow Excel stays disabled while a plant updates and marks a late or offline one", async ({
    page,
}) => {
    const replies = new Map<number, Reply>([
        [11, forecast([1])],
        [
            12,
            forecast([2], {
                forecast_update: {
                    state: "updating",
                    updated_at: null,
                    late: false,
                },
            }),
        ],
    ]);
    await serve(page, [site(11, "East"), site(12, "West")], replies);
    await page.goto("/app/w/1/");
    await expect(line(page, "West")).toContainText("Updating");
    const button = page.getByRole("button", { name: FILE });
    const notice = page.getByText(
        "Updating the forecast; Excel opens once the new figure is ready.",
        { exact: true },
    );
    await expect(button).toBeVisible();
    await expect(button).toBeDisabled();
    await expect(notice).toBeVisible();

    // Once the update is marked late, the workbook opens and marks the superseded column.
    replies.set(
        12,
        forecast([2], {
            forecast_update: {
                state: "updating",
                updated_at: null,
                late: true,
            },
        }),
    );
    await page.clock.fastForward(BEAT_MS);
    await expect(button).toBeEnabled();
    await expect(notice).toHaveCount(0);
    const lateDownload = page.waitForEvent("download");
    await button.click();
    const lateFile = await lateDownload;
    expect((await downloadedRows(lateFile))[0]).toEqual([
        "Date",
        "Start",
        "End",
        "East (MWh)",
        "West · previous forecast (MWh)",
        "Total · includes a previous forecast (MWh)",
    ]);
    expect(await downloadedPairs(lateFile, "About")).toHaveProperty(
        "All plants total · includes a previous forecast (MWh)",
    );

    // Going offline while an update is running stops waiting and marks the superseded column instead.
    replies.set(
        12,
        forecast([2], {
            forecast_update: {
                state: "updating",
                updated_at: null,
                late: false,
            },
        }),
    );
    await page.clock.fastForward(SETTLED_BEAT_MS);
    await expect(button).toBeDisabled();
    await expect(notice).toBeVisible();
    await page.context().setOffline(true);
    await expect(button).toBeEnabled();
    await expect(notice).toHaveCount(0);
    const offlineDownload = page.waitForEvent("download");
    await button.click();
    const offlineFile = await offlineDownload;
    expect((await downloadedRows(offlineFile))[0]).toEqual([
        "Date",
        "Start",
        "End",
        "East (MWh)",
        "West · previous forecast (MWh)",
        "Total · includes a previous forecast (MWh)",
    ]);
    await page.context().setOffline(false);
    await expect(button).toBeDisabled();
    await expect(notice).toBeVisible();
});

for (const language of ["en", "tr"] as const)
    test(`the all-plants download states how many plants carry a previous forecast in ${language}`, async ({
        page,
    }) => {
        await page.clock.install({ time: new Date("2026-11-10T07:00:00Z") });
        const tr = language === "tr";
        const replies = new Map<number, Reply>([
            [11, forecast([1])],
            [12, forecast([2], update("updating", null, true))],
            [13, forecast([3], update("updating", null, true))],
        ]);
        await serve(
            page,
            [site(11, "East"), site(12, "West"), site(13, "North")],
            replies,
            language,
        );
        await page.goto("/app/w/1/");
        const fileArea = page.locator(".portfolio-file");
        const previousLine = fileArea.locator("p.fine");
        await expect(previousLine).toHaveText(
            tr
                ? "3/3 santral · 2 önceki tahmin"
                : "3/3 plants · 2 previous forecasts",
        );

        replies.set(13, forecast([3]));
        await page.clock.fastForward(SETTLED_BEAT_MS);
        await expect(previousLine).toHaveText(
            tr
                ? "3/3 santral · 1 önceki tahmin"
                : "3/3 plants · 1 previous forecast",
        );

        replies.set(12, forecast([2]));
        await page.clock.fastForward(SETTLED_BEAT_MS);
        await expect(previousLine).toHaveText(
            tr ? "3/3 santral" : "3/3 plants",
        );
    });

test("mixed measurement bases stay separate in the all-plants download while keeping suspended and previous plants visible", async ({
    page,
}) => {
    const withBasis = (
        id: number,
        name: string,
        basis: Schemas["MeasurementBasisEnum"],
        change: Partial<Site> = {},
    ): Site =>
        site(id, name, {
            ...change,
            plant: {
                ...plant,
                id: id + 10,
                name,
                current_configuration: {
                    ...plant.current_configuration,
                    measurement_basis: basis,
                },
                parameters: {
                    ...plant.parameters,
                    measurement_basis: basis,
                },
            },
        });
    const sites = [
        withBasis(11, "East", "net_export"),
        withBasis(12, "Roof", "ac_generation"),
        withBasis(13, "Stopped", "net_export", {
            status: "suspended",
            attention: "suspended",
        }),
    ];
    const replies = new Map<number, Reply>([
        [11, forecast([6])],
        [12, forecast([4], update("updating", null, true))],
    ]);
    const { listed } = await serve(page, sites, replies);
    await page.goto("/app/w/1/");
    await expect(line(page, "East")).toHaveText("Tomorrow 6.00 MWh · 09:15");
    await expect(line(page, "Roof")).toHaveText(
        "Tomorrow 4.00 MWh · 09:15 · Updating",
    );
    const saved = async () => {
        const download = page.waitForEvent("download");
        await page.getByRole("button", { name: FILE }).click();
        return download;
    };

    const withSuspended = await saved();
    expect(await downloadedRows(withSuspended)).toEqual([
        [
            "Date",
            "Start",
            "End",
            "East · Energy delivered to the grid (MWh)",
            "Roof · previous forecast · Inverter output (MWh)",
            "Stopped · no forecast · Energy delivered to the grid (MWh)",
            "Energy delivered to the grid · Total (MWh)",
            "Inverter output · Total · includes a previous forecast (MWh)",
        ],
        [
            "2/3 plants · 1 previous forecast · 1 without a forecast · Separate totals by measurement basis · Daily total missing · Some hourly sums missing",
            null,
            null,
            null,
            null,
            null,
            null,
            null,
        ],
        ["2026-11-11", "09:00", "10:00", 6, 4, "No forecast", null, 4],
    ]);
    const suspendedAbout = await downloadedPairs(withSuspended, "About");
    expect(suspendedAbout).not.toHaveProperty(
        "Energy delivered to the grid · Total (MWh)",
    );
    expect(suspendedAbout).toMatchObject({
        "East · Energy delivered to the grid (MWh)": 6,
        "Roof · previous forecast · Inverter output (MWh)": 4,
        "Inverter output · Total · includes a previous forecast (MWh)": 4,
    });

    listed.sites = [
        ...sites,
        withBasis(14, "New roof", "ac_generation", {
            status: "suspended",
            attention: "suspended",
        }),
    ];
    await page.clock.fastForward(SETTLED_BEAT_MS);
    const none =
        "2/4 plants · 1 previous forecast · 2 without a forecast · No portfolio total";
    await expect(page.locator(".portfolio-file p.fine")).toHaveText(none);
    const blocked = await saved();
    for (const sheet of [1, 2])
        expect((await downloadedRows(blocked, sheet))[1]?.[0]).toBe(none);

    // Once all plants in both bases have fresh forecasts, both basis totals stay separate (6 and 4, never 10).
    listed.sites = sites.slice(0, 2);
    replies.set(12, forecast([4], update("updated", "2026-11-10T12:00:00Z")));
    await page.clock.fastForward(SETTLED_BEAT_MS);
    await expect(line(page, "Roof")).toHaveText("Tomorrow 4.00 MWh · 15:00");
    const complete = await saved();
    expect(await downloadedRows(complete)).toEqual([
        [
            "Date",
            "Start",
            "End",
            "East · Energy delivered to the grid (MWh)",
            "Roof · Inverter output (MWh)",
            "Energy delivered to the grid · Total (MWh)",
            "Inverter output · Total (MWh)",
        ],
        [
            "2/2 plants · Separate totals by measurement basis",
            null,
            null,
            null,
            null,
            null,
            null,
        ],
        ["2026-11-11", "09:00", "10:00", 6, 4, 6, 4],
    ]);
    expect(await downloadedPairs(complete, "About")).toMatchObject({
        "East · Energy delivered to the grid (MWh)": 6,
        "Roof · Inverter output (MWh)": 4,
        "Energy delivered to the grid · Total (MWh)": 6,
        "Inverter output · Total (MWh)": 4,
    });
});

test("a stale forecast whose basis changed does not adopt the plant's newer net_export basis", async ({
    page,
}) => {
    const netSite = (id: number, name: string, configId: number): Site =>
        site(id, name, {
            plant: {
                ...plant,
                id: id + 10,
                name,
                current_configuration: {
                    ...plant.current_configuration,
                    id: configId,
                    measurement_basis: "net_export",
                },
                parameters: {
                    ...plant.parameters,
                    measurement_basis: "net_export",
                },
            },
        });
    const sites = [netSite(11, "East", 31), netSite(12, "Roof", 42)];
    const staleAcForecast = forecast([4], {
        forecast_basis: null,
        configuration_id: 41,
        result: {
            ...result([4]),
            configuration: {
                id: 41,
                revision: 1,
                dc_capacity_mw: 5,
                export_limit_mw: null,
                inverter_capacity_mw: 4,
                measurement_basis: "ac_generation",
            },
        },
    });
    const replies = new Map<number, Reply>([
        [11, forecast([6], { configuration_id: 31 })],
        [12, staleAcForecast],
    ]);
    await serve(page, sites, replies);
    await page.goto("/app/w/1/");
    await expect(line(page, "East")).toHaveText("Tomorrow 6.00 MWh · 09:15");
    await expect(line(page, "Roof")).toHaveText("Tomorrow 4.00 MWh · 09:15");
    const saved = async () => {
        const download = page.waitForEvent("download");
        await page.getByRole("button", { name: FILE }).click();
        return download;
    };

    // Case 1: forecast_basis is null, but result.configuration still records ac_generation.
    const withResultConfig = await saved();
    expect(await downloadedRows(withResultConfig)).toEqual([
        [
            "Date",
            "Start",
            "End",
            "East · Energy delivered to the grid (MWh)",
            "Roof · Inverter output (MWh)",
            "Energy delivered to the grid · Total (MWh)",
            "Inverter output · Total (MWh)",
        ],
        [
            "2/2 plants · Separate totals by measurement basis",
            null,
            null,
            null,
            null,
            null,
            null,
        ],
        ["2026-11-11", "09:00", "10:00", 6, 4, 6, 4],
    ]);
    expect(await downloadedPairs(withResultConfig, "About")).toMatchObject({
        "East · Energy delivered to the grid (MWh)": 6,
        "Roof · Inverter output (MWh)": 4,
        "Energy delivered to the grid · Total (MWh)": 6,
        "Inverter output · Total (MWh)": 4,
    });

    // Case 2: forecast_basis and result.configuration are absent, and configuration_id differs from current_configuration.
    replies.set(
        12,
        forecast([4], {
            forecast_basis: null,
            configuration_id: 41,
            ...update("updated", "2026-11-10T12:00:00Z"),
        }),
    );
    await page.clock.fastForward(3 * SETTLED_BEAT_MS);
    await expect(line(page, "Roof")).toHaveText("Tomorrow 4.00 MWh · 15:00");
    const withMismatchedId = await saved();
    expect(await downloadedRows(withMismatchedId)).toEqual([
        [
            "Date",
            "Start",
            "End",
            "East · Energy delivered to the grid (MWh)",
            "Roof (MWh)",
            "Total (MWh)",
        ],
        ["2/2 plants · No portfolio total", null, null, null, null, null],
        ["2026-11-11", "09:00", "10:00", 6, 4, null],
    ]);
    const mismatchedAbout = await downloadedPairs(withMismatchedId, "About");
    expect(mismatchedAbout).not.toHaveProperty("All plants total (MWh)");
    expect(mismatchedAbout).toMatchObject({
        "East · Energy delivered to the grid (MWh)": 6,
        "Roof (MWh)": 4,
    });
});

test("a hidden unread plant is reachable and retried alone without changing file scope", async ({
    page,
}) => {
    const sites = Array.from({ length: 8 }, (_, i) =>
        site(11 + i, i < 2 ? "Twin" : "Plant " + i),
    );
    const replies = new Map<number, Reply>(
        sites.map(({ id }) => [id!, forecast([0])]),
    );
    replies.set(12, 503);
    const { reads, busy } = await serve(page, sites, replies);
    await page.goto("/app/w/1/");
    const summary = page.locator(".portfolio-file p.fine");
    const line = "7/8 plants · 1 unreadable · No portfolio total";
    await expect(summary).toHaveText(line);
    await page.getByRole("searchbox").fill("Plant 4");
    const file = page.waitForEvent("download");
    await page.getByRole("button", { name: FILE }).click();
    for (const sheet of [1, 2])
        expect((await downloadedRows(await file, sheet))[1]?.[0]).toBe(line);
    await summary.getByRole("button", { name: "1 unreadable" }).press("Enter");
    const row = page.locator("#tomorrow-12");
    await expect(row).toBeFocused();
    await expect(row).toContainText("cannot be read");
    const retry = page.getByRole("button", { name: "Try again", exact: true });
    const response = Promise.withResolvers<Forecast>();
    replies.set(12, response.promise);
    await retry.dblclick();
    await expect(row).toContainText("Loading");
    await expect(retry).toBeDisabled();
    await expect(page.getByRole("button", { name: FILE })).toBeDisabled();
    response.resolve(forecast([2], { freshness: "stale" }));
    await expect(summary).toHaveText("8/8 plants · 1 previous forecast");
    expect(reads).toEqual([11, 12, 13, 14, 15, 16, 17, 18, 12]);
    expect(busy.most).toBe(1);
    await expect(retry).toHaveCount(0);
});

test("offset daylight keeps the day sum while a missing contribution blanks only its hours", async ({
    page,
}) => {
    const east = forecast([1, 2]);
    const west = forecast([3, 4]);
    west.result!.intervals = west.result!.intervals!.map((row) => ({
        ...row,
        start: new Date(Date.parse(row.start!) + 3600000).toISOString(),
        end: new Date(Date.parse(row.end!) + 3600000).toISOString(),
    }));
    for (const data of [east, west]) {
        const rows = data.result!.intervals!;
        data.result!.daylight = {
            status: "normal",
            complete: true,
            energy_mwh: data.result!.energy_mwh,
            windows: [{ start: rows[0]!.start, end: rows[1]!.end }],
        };
    }
    await serve(
        page,
        [site(11, "East"), site(12, "West")],
        new Map([
            [11, east],
            [12, west],
        ]),
    );
    await page.goto("/app/w/1/");
    const notice = "2/2 plants · Some hourly sums missing";
    await expect(page.locator(".portfolio-file p.fine")).toHaveText(notice);
    const file = page.waitForEvent("download");
    await page.getByRole("button", { name: FILE }).click();
    const rows = await downloadedRows(await file);
    expect(rows[1]?.[0]).toBe(notice);
    expect(rows.slice(2).map((row) => row.at(-1))).toEqual([null, 5, null]);
    expect(await downloadedPairs(await file, "About")).toHaveProperty(
        "All plants total (MWh)",
        10,
    );
});

test("different local days keep common hours but never a combined daily amount", async ({
    page,
}) => {
    await serve(
        page,
        [site(11, "East"), site(12, "West", { timezone: "Europe/Berlin" })],
        new Map([
            [11, forecast([1])],
            [12, forecast([2], { timezone: "Europe/Berlin" })],
        ]),
    );
    await page.goto("/app/w/1/");
    const notice = "2/2 plants · Daily total missing";
    await expect(page.locator(".portfolio-file p.fine")).toHaveText(notice);
    const file = page.waitForEvent("download");
    await page.getByRole("button", { name: FILE }).click();
    const rows = await downloadedRows(await file);
    expect(rows[0]?.[4]).toContain("2026-11-11 Europe/Berlin");
    expect(rows[2]?.slice(0, 3)).toEqual(["2026-11-11", "06:00", "07:00"]);
    expect(rows[1]?.[0]).toBe(notice);
    expect(rows[2]?.at(-1)).toBe(3);
    expect(await downloadedPairs(await file, "About")).not.toHaveProperty(
        "All plants total (MWh)",
    );
});

test("a refused refresh drops the previous value and a failed retry obeys the rate hold even without a file", async ({
    page,
}) => {
    const replies = new Map<number, Reply>([
        [11, forecast([5])],
        [12, 503],
    ]);
    const { reads } = await serve(
        page,
        [site(11, "East"), site(12, "West")],
        replies,
    );
    await page.goto("/app/w/1/");
    const retry = page.getByRole("button", { name: "Try again", exact: true });
    await expect(retry).toBeEnabled();
    replies.set(11, 403);
    await page.clock.fastForward(3 * SETTLED_BEAT_MS);
    await expect(line(page, "East")).toContainText("cannot be read");
    await expect(page.getByRole("button", { name: FILE })).toHaveCount(0);
    await expect(retry).toBeEnabled();
    const before = reads.length;
    replies.set(12, 429);
    await retry.click();
    await expect(retry).toBeDisabled();
    expect(reads.slice(before)).toEqual([12]);
    await expect(page.locator(".portfolio-file p.fine")).toHaveText(
        "0/2 plants · 2 unreadable",
    );
});

test("a trimmed zero at sunrise cannot count as an available hourly sum", async ({
    page,
}) => {
    await serve(
        page,
        [site(11, "East"), site(12, "West")],
        new Map([
            [11, forecast([0, 2])],
            [12, forecast([0, null])],
        ]),
    );
    await page.goto("/app/w/1/");
    const file = page.waitForEvent("download");
    await page.getByRole("button", { name: FILE }).click();
    const rows = await downloadedRows(await file);
    expect(rows.slice(2).map((row) => row.at(-1))).toEqual([null]);
    const notice = "2/2 plants · 1 incomplete · No portfolio total";
    await expect(page.locator(".portfolio-file p.fine")).toHaveText(notice);
    expect(rows[1]?.[0]).toBe(notice);
});

test("an inactive first plant cannot set the hourly clock", async ({
    page,
}) => {
    await serve(
        page,
        [
            site(11, "Idle", { status: "suspended", attention: "suspended" }),
            site(12, "West", { timezone: "Europe/Berlin" }),
        ],
        new Map([[12, forecast([4], { timezone: "Europe/Berlin" })]]),
    );
    await page.goto("/app/w/1/");
    const file = page.waitForEvent("download");
    await page.getByRole("button", { name: FILE }).click();
    expect((await downloadedRows(await file))[2]?.slice(0, 3)).toEqual([
        "2026-11-11",
        "07:00",
        "08:00",
    ]);
    expect((await downloadedPairs(await file, "About"))["Time zone"]).toContain(
        "UTC+1",
    );
});

test("retry of a cached empty answer waits for recovery across a poll", async ({
    page,
}) => {
    const replies = new Map<number, Reply>([
        [11, forecast([5])],
        [12, waiting()],
    ]);
    const { reads, busy, listed } = await serve(
        page,
        [site(11, "East"), site(12, "West")],
        replies,
    );
    await page.goto("/app/w/1/");
    await expect(line(page, "West")).toContainText("No forecast");
    replies.set(12, 503);
    await page.clock.fastForward(3 * SETTLED_BEAT_MS);
    const retry = page.getByRole("button", { name: "Try again", exact: true });
    await expect(retry).toBeEnabled();
    const response = Promise.withResolvers<Forecast>();
    replies.set(12, response.promise);
    const count = reads.length;
    await retry.click();
    await expect.poll(() => reads.slice(count)).toEqual([12]);
    await expect(line(page, "West")).toContainText("Loading");
    const file = page.getByRole("button", { name: FILE });
    await expect(file).toBeDisabled();
    replies.set(13, forecast([6]));
    listed.sites = [...listed.sites, site(13, "South")];
    await page.clock.fastForward(BEAT_MS);
    await expect(line(page, "South")).toContainText("Loading");
    expect(reads.slice(count)).toEqual([12]);
    response.resolve(forecast([4]));
    await expect(line(page, "South")).toContainText("6.00 MWh");
    await expect(line(page, "West")).toContainText("4.00 MWh");
    expect(reads.slice(count)).toEqual([12, 13]);
    await expect(file).toBeEnabled();
    expect(busy.most).toBe(1);
});

test("both local forecast dates survive a download across time zones", async ({
    page,
}) => {
    await page.clock.setFixedTime(new Date("2026-11-10T19:00:00Z"));
    const later = "2026-11-12";
    const timezone = "Asia/Tokyo";
    const east = forecast([4], { timezone, date: later });
    east.result!.intervals![0] = {
        start: later + "T06:00:00Z",
        end: later + "T07:00:00Z",
        energy_mwh: 4,
        mean_power_mw: 4,
    };
    await serve(
        page,
        [site(11, "East", { timezone }), site(12, "West")],
        new Map([
            [11, east],
            [12, forecast([2])],
        ]),
        "en",
        new Map([[11, later]]),
    );
    await page.goto("/app/w/1/");
    const file = page.waitForEvent("download");
    await page.getByRole("button", { name: FILE }).click();
    const download = await file;
    expect(download.suggestedFilename()).toContain("2026-11-11-2026-11-12");
    const about = await downloadedPairs(download, "About");
    expect(about.Date).toBe("2026-11-11 / 2026-11-12");
    expect(about["Time zone"]).toBe("UTC");
    expect(
        (await downloadedRows(download))
            .slice(2)
            .map((row) => [row[0], row.at(-1)]),
    ).toEqual([
        [TOMORROW, null],
        [later, null],
    ]);
});

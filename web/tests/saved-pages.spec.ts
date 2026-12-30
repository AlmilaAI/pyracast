import { expect, test } from "@playwright/test";
import { routes } from "../src/lib/routes";
import { deadline } from "../src/lib/saved/deadline";
import {
    writeDays,
    type DaysAnswer as StoreDaysAnswer,
} from "../src/lib/saved/store";
import type { components } from "../src/lib/schema";
import { instant } from "./support/test";
import {
    savedDatabase,
    type SavedDatabase,
    type SavedRecords,
} from "./support/worker-database";
import { refusalCases } from "./support/saved-copy";
import { loadScript, SCOPE, type ScriptOptions } from "./support/worker-script";
import { workerState } from "./support/worker-state";
import { forecastIssue } from "./support/forecast-series";
import { defaultDisplayUnits, unlicensed800KwUnits } from "./support/workspace";

const NOW = instant.getTime();
const HOUR = 3_600_000;
const DAY = 24 * HOUR;
const ORIGIN = new URL(SCOPE).origin;
const TOKEN = "0123456789abcdef0123456789abcdef";
const KEY = { tenant: 3, site: 5, plant: 8 };
const NOTICE_POLICY =
    "default-src 'none'; style-src 'unsafe-inline'; form-action 'none'; base-uri 'none'; frame-ancestors 'none'";
const WORKER = "../public/app/sw.js";
const EXPIRED =
    "The saved figures were removed from this device because no one signed in here for 90 days or the device clock was changed.";
const REMOVED = "The saved figures were removed from this device.";

type Language = "en" | "tr";
type Row = Record<string, unknown>;
type DaysAnswer = components["schemas"]["PlantDaysOutput"];

const holder = (overrides: Row = {}) => ({
    user: 7,
    language: "en",
    session: "tag-1",
    active: true,
    confirmedAt: NOW - DAY,
    removal: TOKEN,
    retryAt: null,
    ...overrides,
});

const plant = (overrides: Row = {}) => ({
    ...KEY,
    name: "North field",
    workspace: "Solar Co",
    openedAt: NOW - 2 * HOUR,
    attemptedAt: NOW - 3 * HOUR,
    refreshedAt: NOW - 3 * HOUR,
    displayUnits: defaultDisplayUnits,
    ...overrides,
});

const emitted = (time: number) =>
    new Date(time).toISOString().replace(".000Z", "Z");

function intervals(first: string, count: number, length = HOUR) {
    const start = Date.parse(first);
    return Array.from({ length: count }, (_, index) => ({
        start: emitted(start + index * length),
        end: emitted(start + (index + 1) * length),
    }));
}

const hours = (date: string, count: number) =>
    intervals(`${date}T09:00:00Z`, count);

const energyRows = (
    first: string,
    values: (number | null)[],
    length = HOUR,
) => {
    const times = intervals(first, values.length, length);
    return values.map((mwh, index) => ({
        ...times[index]!,
        mwh,
        affected_mwh: null,
    }));
};

function forecastDay(date: string, overrides: Row = {}) {
    const previous = emitted(Date.parse(date) - DAY).slice(0, 10);
    const issue = {
        ...forecastIssue,
        slot_at: `${previous}T06:00:00Z`,
        issued_at: `${previous}T06:15:00Z`,
    };
    const rows = hours(date, 3).map((interval, index) => ({
        ...interval,
        mwh: [0.5, 1.23456, null][index],
        affected_mwh: null,
    }));
    return {
        ...KEY,
        kind: "forecast",
        date,
        timezone: "UTC",
        freshness: date < emitted(NOW).slice(0, 10) ? "archived" : "fresh",
        stale_reason: null,
        unavailable_reason: null,
        issue: overrides.unavailable_reason ? null : issue,
        total_mwh: 1.73456,
        partial: false,
        affected: null,
        rows,
        ...overrides,
    };
}

function productionDay(date: string, overrides: Row = {}) {
    const rows = hours(date, 3).map((interval, index) => ({
        ...interval,
        mwh: [0.25, 0.5, null][index],
        quality: ["valid", "curtailed", null][index],
        source: ["settlement_injection", "realtime_generation", null][index],
        provisional: [false, true, null][index],
    }));
    return {
        ...KEY,
        kind: "production",
        date,
        timezone: "UTC",
        total_mwh: 0.75,
        complete: false,
        rows,
        ...overrides,
    };
}

function copy(records: SavedRecords = {}) {
    return savedDatabase({
        records: {
            holder: holder(),
            plants: [plant()],
            days: [],
            ...records,
        },
    });
}

const savedWorker = (database: SavedDatabase, options: ScriptOptions = {}) =>
    loadScript(WORKER, {
        database,
        now: NOW,
        zone: "Europe/Istanbul",
        ...options,
    });

async function visit(worker: ReturnType<typeof loadScript>, address: string) {
    const { answer } = await worker.navigate({
        url: `${ORIGIN}${address}`,
        mode: "same-origin",
        display: "installed",
    });
    expect(answer).toBeDefined();
    return answer!;
}

async function savedAnswer(
    address: string,
    database = copy(),
    options: ScriptOptions = {},
) {
    const answer = await visit(savedWorker(database, options), address);
    return { response: answer, body: await answer.text(), database };
}

function manualTimers() {
    const pending = new Set<() => void>();
    return {
        setTimeout: (run: () => void) => {
            const timer = () => run();
            pending.add(timer);
            return timer;
        },
        clearTimeout: (timer: unknown) => {
            pending.delete(timer as () => void);
        },
        fire: () => {
            for (const timer of [...pending]) {
                pending.delete(timer);
                timer();
            }
        },
    };
}

function clock(start: number) {
    let time = start;
    return {
        now: () => time,
        advance: (by: number) => {
            time += by;
        },
    };
}

const savedPage = async (
    address: string,
    database?: ReturnType<typeof copy>,
    options?: ScriptOptions,
) => (await savedAnswer(address, database, options)).body;

const plantAddress = (
    kind: "forecast" | "production" = "forecast",
    date?: string,
) => routes.plant(KEY.tenant, KEY.site, kind, { date });

const links = (body: string) =>
    [...body.matchAll(/<a href="([^"]*)"[^>]*>([^<]*)<\/a>/g)].map(
        ([, href = "", text = ""]) => [href.replaceAll("&amp;", "&"), text],
    );

const tableRows = (body: string) =>
    [...body.matchAll(/<tr><td>(.*?)<\/tr>/g)].map(([row]) =>
        [...row.matchAll(/<td[^>]*>([^<]*)<\/td>/g)].map(([, cell]) => cell),
    );

function bars(body: string, kind: string, full = false) {
    const charts = body.split('<div class="focused-chart">');
    const chart = full ? charts[0] : charts.at(-1);
    return (
        chart?.match(
            new RegExp(
                '<rect class="' +
                    kind +
                    '"|<line class="zero zero-' +
                    kind +
                    '"',
                "g",
            ),
        )?.length ?? 0
    );
}

for (const language of ["en", "tr"] as const) {
    for (const rule of ["closest_to_production", "latest", undefined]) {
        test(`a saved forecast with ${rule ?? "no rule"} shows only the data time in ${language}`, async () => {
            const date = "2026-11-11";
            const body = await savedPage(
                plantAddress("forecast", date),
                copy({
                    holder: holder({ language }),
                    days: [forecastDay(date, rule ? { rule } : {})],
                }),
            );
            const dataLine = body.match(/<div class="meta">.*?<\/div>/s)?.[0];
            const time =
                language === "tr"
                    ? "Tahmin verisi: 10 Kas 2026 06:00"
                    : "Forecast data: Nov 10, 2026, 06:00";
            expect(dataLine).toBe(`<div class="meta"><p>${time}</p></div>`);
        });
    }
}

for (const extra of [{}, { version: "open-blend-v7" }]) {
    test(`a saved forecast shows its issue time with ${"version" in extra ? "an extra field" : "only the issue times"}`, async () => {
        const date = "2026-11-11";
        const day = forecastDay(date, {
            issue: {
                slot_at: "2026-11-10T06:00:00Z",
                issued_at: "2026-11-10T06:15:00Z",
                ...extra,
            },
        });

        const body = await savedPage(
            plantAddress("forecast", date),
            copy({ days: [day] }),
        );

        expect(body).toContain("Forecast data: Nov 10, 2026, 06:00");
    });
}

for (const readOn of ["2026-11-11", null]) {
    test(`an older copy shows only forecast days in its window (${readOn ?? "plant-local today"})`, async () => {
        const last = "2026-11-13";
        const outside = "2026-11-14";
        const database = copy({
            plants: [plant({ readOn, timezone: "Europe/Istanbul" })],
            days: [
                forecastDay("2026-11-03"),
                forecastDay("2026-11-04"),
                forecastDay(last, {
                    issue: { ...forecastIssue, version: "open-blend-v7" },
                }),
                forecastDay(outside),
            ],
        });
        const options = {
            now: Date.parse(
                readOn ? "2026-11-12T20:30:00Z" : "2026-11-10T21:30:00Z",
            ),
        };
        const saved = await savedPage(
            plantAddress("forecast", last),
            database,
            options,
        );
        expect(shownDay(saved)).toBe(last);
        expect(saved).toContain("Forecast data:");
        expect(links(saved).map(([href]) => href)).not.toContain(
            plantAddress("forecast", outside),
        );

        const absent = await savedPage(
            plantAddress("forecast", outside),
            database,
            options,
        );
        expect(absent).toContain("This day is not saved on this device.");
        expect(heldDates(absent)).toEqual(["2026-11-04", last]);
        const before = await savedPage(
            plantAddress("forecast", "2026-11-04"),
            database,
            options,
        );
        expect(links(before).map(([href]) => href)).not.toContain(
            plantAddress("forecast", "2026-11-03"),
        );
    });
}

for (const [language, mark] of [
    ["en", "Calculated afterwards"],
    ["tr", "Sonradan hesaplandı"],
] as const) {
    test(`a saved day says that its forecast was calculated afterwards (${language})`, async () => {
        const date = "2026-11-10";
        const shown = (made: object) =>
            savedPage(
                plantAddress("forecast", date),
                copy({
                    holder: holder({ language }),
                    days: [
                        forecastDay(date, {
                            freshness: "archived",
                            ...made,
                        }),
                    ],
                }),
            );
        const calculated = await shown({ calculated_afterwards: true });
        expect(calculated).toContain(mark);
        expect(calculated).toContain('class="totals"');
        const issued = await shown({ calculated_afterwards: false });
        expect(issued).not.toContain(mark);
        expect(issued).toEqual(await shown({}));
    });
}

test("an issued forecast without provider metadata shows its total, bars and data time", async () => {
    const date = "2026-11-11";
    const issued = forecastDay(date);
    const legacy = {
        ...issued,
        source_kind: "forecast",
        collected_at: issued.issue?.issued_at,
        rows: issued.rows.map((row) => ({ ...row, sources: null })),
    };
    const address = plantAddress("forecast", date);
    const saved = await savedPage(address, copy({ days: [issued] }));
    expect(saved).toContain("Forecast data: Nov 10, 2026, 06:00");
    expect(saved).toContain('class="totals"');
    expect(saved).toContain('<svg role="img"');
    expect(saved).toEqual(await savedPage(address, copy({ days: [legacy] })));
    expect(saved).toEqual(
        await savedPage(
            address,
            copy({
                days: [
                    { ...legacy, collected_at: "2026-02-30T06:00:00+00:00" },
                ],
            }),
        ),
    );
});

test("a saved missing forecast without provider metadata shows only the empty state", async () => {
    const date = "2026-11-11";
    const missing = forecastDay(date, {
        freshness: "missing",
        unavailable_reason: "forecast_unavailable",
        issue: null,
        total_mwh: null,
        rows: [],
    });
    const address = plantAddress("forecast", date);
    const saved = await savedPage(address, copy({ days: [missing] }));
    expect(saved.match(/<p class="mark">[^<]+<\/p>/g)).toEqual([
        '<p class="mark">No forecast data for this day.</p>',
    ]);
    expect(saved).not.toMatch(/class="totals"|<svg role="img"|Forecast data:/);
    const legacy = { ...missing, source_kind: "forecast", collected_at: null };
    expect(await savedPage(address, copy({ days: [legacy] }))).toEqual(saved);
});

test("a stored past estimate without an issue shows the offline empty state", async () => {
    const date = "2026-11-09";
    const missing = forecastDay(date, {
        freshness: "missing",
        unavailable_reason: "forecast_unavailable",
        issue: null,
        total_mwh: null,
        rows: [],
    });
    const address = plantAddress("forecast", date);
    const stored = {
        ...missing,
        retrospective: {
            energy_mwh: 22,
            complete: true,
            intervals: hours(date, 1).map((hour) => ({
                ...hour,
                mean_power_mw: 22,
                energy_mwh: 22,
            })),
        },
    };
    for (const [savedPlant, line] of [
        [plant(), "Connect to the internet to check this day's forecast."],
        [
            plant({ readOn: "2026-11-11", timezone: "UTC" }),
            "No forecast data for this day.",
        ],
    ] as const) {
        const saved = await savedPage(
            address,
            copy({ plants: [savedPlant], days: [stored] }),
        );
        expect(saved).toEqual(
            await savedPage(
                address,
                copy({ plants: [savedPlant], days: [missing] }),
            ),
        );
        expect(saved.match(/<p class="mark">[^<]+<\/p>/g)).toEqual([
            `<p class="mark">${line}</p>`,
        ]);
        expect(saved).not.toMatch(
            /calculated afterwards|sonradan hesaplanan|model forecast|model tahmini|class="totals"|<svg role="img"/i,
        );
    }
});

test("a past day shows only a forecast checked after the plant's midnight", async () => {
    const date = "2026-11-10";
    const beforeMidnight = Date.parse(`${date}T20:59:59Z`);
    const afterMidnight = beforeMidnight + 1000;
    const address = plantAddress("forecast", date);
    const previous = Date.parse("2026-11-09T06:50:00Z");
    const issue = (at: number) => ({
        ...forecastIssue,
        slot_at: emitted(at),
        issued_at: emitted(at + 7 * 60_000),
    });
    const copyWithIssue = (at: number, freshness = "fresh") =>
        copy({
            days: [
                forecastDay(date, {
                    timezone: "Europe/Istanbul",
                    issue: issue(at),
                    freshness,
                    affected: {
                        status: "outage_over",
                        total_mwh: 1,
                        partial: false,
                    },
                }),
            ],
        });
    const sameDay = copyWithIssue(Date.parse(`${date}T06:15:00Z`));
    const localClock = (now: number) => ({ now, zone: "America/Los_Angeles" });
    const before = await savedPage(
        address,
        sameDay,
        localClock(beforeMidnight),
    );
    expect(before).toContain("Forecast data:");
    expect(bars(before, "energy")).toBe(2);
    expect(before.match(/class="total"/g)).toHaveLength(2);

    for (const database of [copyWithIssue(previous), sameDay]) {
        const after = await savedPage(
            address,
            database,
            localClock(afterMidnight),
        );
        expect(after).toContain(
            "Connect to the internet to check this day's forecast.",
        );
        expect(after).not.toContain('class="total"');
        expect(after).not.toContain("Forecast data:");
        expect(bars(after, "energy")).toBe(0);
    }

    const archived = await savedPage(
        address,
        copyWithIssue(previous, "archived"),
        localClock(afterMidnight),
    );
    expect(archived).toContain("Forecast data: Nov 9, 2026, 09:50");
    expect(bars(archived, "energy")).toBe(2);

    const pinned = await savedPage(
        `${address}&forecast=best`,
        copyWithIssue(previous, "archived"),
        localClock(afterMidnight),
    );
    expect(pinned).toContain(
        "Connect to the internet to check this day's forecast.",
    );
    expect(pinned).not.toContain("Forecast data:");
});

test("the saved plant zone governs the ended day and its update time", async () => {
    const date = "2026-11-10";
    const address = plantAddress("forecast", date);
    const now = Date.parse("2026-11-10T21:01:00Z");
    const record = plant({ timezone: "Europe/Istanbul", readOn: "2026-11-11" });
    const saved = (freshness: string) =>
        copy({
            plants: [record],
            days: [
                forecastDay(date, {
                    timezone: "UTC",
                    freshness,
                    issue: {
                        ...forecastIssue,
                        slot_at: "2026-11-09T05:50:00Z",
                        issued_at: "2026-11-09T05:57:00Z",
                    },
                }),
            ],
        });
    const fresh = await savedPage(address, saved("fresh"), { now });
    expect
        .soft(fresh)
        .toContain("Connect to the internet to check this day's forecast.");
    expect.soft(fresh).not.toContain("Forecast data:");
    const archived = await savedPage(address, saved("archived"), { now });
    expect.soft(archived).toContain("Forecast data: Nov 9, 2026, 08:50");
    expect(archived).toContain('<details class="interval-values" open>');
    const upcoming = copy({
        plants: [record],
        days: ["2026-11-11", "2026-11-12"].map((day) =>
            forecastDay(day, { timezone: "UTC" }),
        ),
    });
    const defaultDay = await savedPage(plantAddress(), upcoming, { now });
    expect(defaultDay).toContain('<h2><time datetime="2026-11-12">');
});

test("only valid forecast choices hold back the saved Automatic forecast", async () => {
    const date = "2026-11-11";
    const address = plantAddress("forecast", date);
    for (const choice of [
        "",
        "zero",
        "0",
        "-1",
        "01",
        "1.5",
        "9007199254740992",
    ]) {
        const body = await savedPage(
            `${address}&forecast=${choice}`,
            copy({ days: [forecastDay(date)] }),
        );
        expect(body).toContain("Forecast data:");
    }
    const body = await savedPage(
        `${address}&forecast=42`,
        copy({ days: [forecastDay(date)] }),
    );
    expect(body).toContain(
        "Connect to the internet to check this day's forecast.",
    );
    expect(body).not.toContain("Forecast data:");
});

test("the offline copy names a missing past forecast only when its read checked the ended day", async () => {
    const date = "2026-11-10";
    const now = Date.parse("2026-11-10T21:00:00Z");
    const address = plantAddress("forecast", date);
    for (const [readOn, timezone] of [
        [undefined, "Europe/Istanbul"],
        ["2026-11-09", "Europe/Istanbul"],
        [date, "Europe/Istanbul"],
        ["2026-11-11", undefined],
        ["2026-11-11", "Mars/Olympus"],
        ["2026-11-11", "Europe/Istanbul"],
    ]) {
        const database = copy({
            plants: [plant({ readOn, timezone, refreshedAt: now })],
            days: [
                forecastDay(date, {
                    timezone: "Europe/Istanbul",
                    freshness: "missing",
                    unavailable_reason: "forecast_unavailable",
                    total_mwh: null,
                    rows: [],
                }),
            ],
        });
        const body = await savedPage(address, database, { now: now + 1000 });
        expect(body).toContain(
            readOn === "2026-11-11" && timezone === "Europe/Istanbul"
                ? "No forecast data for this day."
                : "Connect to the internet to check this day's forecast.",
        );
    }
});

function chartEdges(body: string) {
    const chart = body.split('<div class="focused-chart">').at(-1);
    const axis =
        chart?.match(/<div class="chart-time">(.*?)<\/div>/)?.[1] ?? "";
    const ticks = [...axis.matchAll(/>([^<>]+)<\/span>/g)];
    return [ticks[0]?.[1], ticks.at(-1)?.[1]];
}

function totalText(label: string, value: string, detail?: string) {
    return `<p class="total"><span>${label}</span>
<strong>${value} <span>MWh</span></strong>
${detail ? `<small>${detail}</small>` : ""}`;
}

const shownDay = (body: string) => body.match(/<time datetime="([^"]+)">/)?.[1];

const bothLanguages = (body: string) =>
    body.includes('<section lang="en">') &&
    body.includes('<section lang="tr">');

const expectNotice = (body: string) => {
    expect(bothLanguages(body)).toBe(true);
    expect(links(body)).toEqual([
        ["", "Try again"],
        ["", "Tekrar dene"],
    ]);
};

const heldDates = (body: string) =>
    links(body)
        .map(([href]) => href?.match(/\?date=(.+)$/)?.[1])
        .filter(Boolean);

const LABELS: Record<Language, Record<string, string>> = {
    en: {
        title: "Pyracast cannot be reached · Saved on this device",
        read: "Read from the server on Nov 10, 2026, 12:00 GMT+3, 3 hours ago.",
        day: "Plant local time · UTC",
        data: "Forecast data: Nov 10, 2026, 06:00",
        stale: "Newer forecast data was not available.",
        total: totalText("Forecast", "1.73", "partial estimate"),
        affected: totalText("If the outage ends", "1.20"),
        curve: ", Forecast and If the outage ends. See the interval values",
        legend: "Left bar: Forecast. Right bar: If the outage ends.",
        baseColumn: '<th scope="col">Forecast (MWh)</th>',
        column: '<th scope="col">If the outage ends (MWh)</th>',
        heading: "<h1><bdi>North field</bdi></h1>",
        caption: "<caption>Energy per interval</caption>",
    },
    tr: {
        title: "Bu cihazda kayıtlı",
        read: "Sunucudan okunma: 10 Kas 2026 12:00 GMT+3, 3 saat önce.",
        day: "Santral saati · UTC",
        data: "Tahmin verisi: 10 Kas 2026 06:00",
        stale: "Daha yeni tahmin verisi alınamadı.",
        total: totalText("Tahmin", "1,73", "kısmi tahmin"),
        affected: totalText("Kesinti biterse", "1,20"),
        curve: ", Tahmin ve Kesinti biterse. Ayrıntılar",
        legend: "Soldaki çubuk: Tahmin. Sağdaki çubuk: Kesinti biterse.",
        baseColumn: '<th scope="col">Tahmin (MWh)</th>',
        column: '<th scope="col">Kesinti biterse (MWh)</th>',
        heading: "<h1><bdi>North field</bdi></h1>",
        caption: "<caption>Aralık başına enerji</caption>",
    },
};

if (workerState === "figures")
    test.describe("the worker without a connection", () => {
        test.describe("a saved forecast page", () => {
            for (const language of ["en", "tr"] as const) {
                const day = "2026-11-11";
                const unissued: Row = forecastDay(day);
                delete unissued.issue;
                const absent = {
                    freshness: "missing",
                    total_mwh: null,
                    rows: [],
                };
                for (const [name, rejected] of [
                    [
                        "rows with a null issue",
                        forecastDay(day, { issue: null }),
                    ],
                    ["rows without an issue field", unissued],
                    [
                        "totals without rows or an issue",
                        {
                            ...unissued,
                            rows: [],
                            affected: {
                                status: "estimated",
                                total_mwh: 1.2,
                                partial: false,
                            },
                        },
                    ],
                    [
                        "estimated actuals with an issue",
                        forecastDay(day, {
                            source_kind: "estimated_actuals",
                            issue: forecastIssue,
                        }),
                    ],
                    [
                        "mixed figures with an issue",
                        forecastDay(day, {
                            source_kind: "mixed",
                            issue: forecastIssue,
                        }),
                    ],
                    [
                        "sources on one row of an issued forecast",
                        forecastDay(day, {
                            issue: forecastIssue,
                            rows: forecastDay(day).rows.map((row, index) =>
                                index === 0
                                    ? { ...row, sources: ["forecast"] }
                                    : row,
                            ),
                        }),
                    ],
                    [
                        "unavailable estimated actuals",
                        forecastDay(day, {
                            ...absent,
                            source_kind: "estimated_actuals",
                            unavailable_reason: "estimated_actuals_unavailable",
                        }),
                    ],
                ] as const) {
                    test(`a saved page omits ${name} and retains adjacent forecasts in ${language}`, async () => {
                        const body = await savedPage(
                            plantAddress("forecast", day),
                            copy({
                                holder: holder({ language }),
                                days: [
                                    forecastDay("2026-11-10", {
                                        issue: forecastIssue,
                                    }),
                                    rejected,
                                    forecastDay("2026-11-12", {
                                        issue: forecastIssue,
                                    }),
                                ],
                            }),
                        );
                        expect.soft(shownDay(body)).toBeUndefined();
                        expect
                            .soft(heldDates(body))
                            .toEqual(["2026-11-10", "2026-11-12"]);
                        expect(body).not.toMatch(
                            /class="totals"|<svg role="img"|<table|Source:|Kaynak:|Forecast data:|Tahmin verisi:/,
                        );
                    });
                }

                test(`a saved day with no forecast shows only its reason in ${language}`, async () => {
                    const body = await savedPage(
                        plantAddress("forecast", day),
                        copy({
                            holder: holder({ language }),
                            days: [
                                forecastDay(day, {
                                    ...absent,
                                    unavailable_reason: "forecast_unavailable",
                                    issue: null,
                                }),
                            ],
                        }),
                    );
                    expect(shownDay(body)).toBe(day);
                    expect(body.match(/<p class="mark">[^<]+<\/p>/g)).toEqual([
                        language === "tr"
                            ? '<p class="mark">Bu gün için tahmin verisi yok.</p>'
                            : '<p class="mark">No forecast data for this day.</p>',
                    ]);
                    expect(body).not.toMatch(
                        /class="totals"|<svg role="img"|<table|Source:|Kaynak:|Forecast data:|Tahmin verisi:/,
                    );
                });

                test(`a published forecast appears among the saved days in ${language}`, async () => {
                    const database = copy({
                        holder: holder({ language }),
                        days: [
                            forecastDay("2026-11-09"),
                            forecastDay("2026-11-10", { issue: null }),
                            forecastDay("2026-11-11", { issue: forecastIssue }),
                        ],
                    });
                    const strip = await savedPage(
                        plantAddress("forecast", "2026-11-13"),
                        database,
                    );
                    expect(heldDates(strip)).toEqual([
                        "2026-11-09",
                        "2026-11-11",
                    ]);
                    const body = await savedPage(
                        plantAddress("forecast", "2026-11-11"),
                        database,
                    );
                    expect(shownDay(body)).toBe("2026-11-11");
                    expect(body).toMatch(/<svg role="img" aria-label="[^"]+"/);
                    expect(bars(body, "energy")).toBe(2);
                });

                for (const staleReason of ["collection_overdue"]) {
                    test(`a saved forecast shows its update time and stale figures after ${staleReason} in ${language}`, async () => {
                        const body = await savedPage(
                            plantAddress("forecast", "2026-11-11"),
                            copy({
                                holder: holder({ language }),
                                days: [
                                    forecastDay("2026-11-11", {
                                        issue: forecastIssue,
                                        timezone: "Europe/Istanbul",
                                        freshness: "stale",
                                        stale_reason: staleReason,
                                    }),
                                ],
                            }),
                            { zone: "America/Los_Angeles" },
                        );
                        const tr = language === "tr";
                        expect(body).toMatch(
                            tr
                                ? /Tahmin verisi: 10 Kas 2026 09:00/
                                : /Forecast data: Nov 10, 2026, 09:00/,
                        );
                        expect(body).toContain(
                            tr
                                ? "Daha yeni tahmin verisi alınamadı."
                                : "Newer forecast data was not available.",
                        );
                        expect(body).not.toContain(
                            tr ? "Kaynak: Tahmin." : "Source: Forecast.",
                        );
                        expect(bars(body, "energy")).toBe(2);
                    });
                }
            }

            for (const [field, issue] of Object.entries({
                structure: [],
                slot: { ...forecastIssue, slot_at: "soon" },
                update: { ...forecastIssue, issued_at: null },
            })) {
                test(`a malformed forecast ${field} leaves the other saved days available`, async () => {
                    const body = await savedPage(
                        plantAddress("forecast", "2026-11-11"),
                        copy({
                            days: [
                                forecastDay("2026-11-11", { issue }),
                                forecastDay("2026-11-12"),
                            ],
                        }),
                    );
                    expect(shownDay(body)).toBeUndefined();
                    expect(heldDates(body)).toEqual(["2026-11-12"]);
                });
            }

            test("an unavailable forecast with an issue leaves the other saved days available", async () => {
                const body = await savedPage(
                    plantAddress("forecast", "2026-11-11"),
                    copy({
                        days: [
                            forecastDay("2026-11-11", {
                                freshness: "missing",
                                unavailable_reason: "forecast_unavailable",
                                total_mwh: null,
                                rows: [],
                                affected: null,
                                issue: forecastIssue,
                            }),
                            forecastDay("2026-11-12"),
                        ],
                    }),
                );
                expect(shownDay(body)).toBeUndefined();
                expect(heldDates(body)).toEqual(["2026-11-12"]);
            });

            for (const language of ["en", "tr"] as const)
                test(`shows a held day with the labels of its read, the curve and the table in ${language}`, async () => {
                    const { response, body } = await savedAnswer(
                        plantAddress("forecast", "2026-11-11"),
                        copy({
                            holder: holder({ language }),
                            days: [
                                forecastDay("2026-11-11", {
                                    freshness: "stale",
                                    stale_reason: "collection_overdue",
                                    partial: true,
                                    affected: {
                                        status: "outage_over",
                                        total_mwh: 1.2,
                                        partial: false,
                                    },
                                }),
                            ],
                        }),
                    );
                    expect(response.status).toBe(503);
                    expect(response.headers.get("cache-control")).toBe(
                        "no-store",
                    );
                    expect(
                        response.headers.get("content-security-policy"),
                    ).toBe(NOTICE_POLICY);
                    expect(body).toContain(`<html lang="${language}">`);
                    const labels = LABELS[language];
                    for (const label of Object.values(labels))
                        expect(body).toContain(label);
                    expect(body).not.toMatch(
                        /normal capacity|normal kapasite|Day total|Gün toplamı|Energy \(MWh\)|Enerji \(MWh\)/,
                    );
                    expect(links(body)).toContainEqual([
                        "",
                        language === "en" ? "Try again" : "Tekrar dene",
                    ]);
                    expect(body).toMatch(/<svg role="img" aria-label="[^"]+"/);
                    expect(bars(body, "energy")).toBe(2);
                    expect(bars(body, "affected")).toBe(0);
                    expect(tableRows(body)).toEqual([
                        [
                            "09:00–10:00",
                            language === "en" ? "0.500" : "0,500",
                            "—",
                        ],
                        [
                            "10:00–11:00",
                            language === "en" ? "1.235" : "1,235",
                            "—",
                        ],
                        ["11:00–12:00", "—", "—"],
                    ]);
                    expect(body).not.toMatch(
                        /<script|<meta[^>]+http-equiv|<form|<iframe/i,
                    );
                    expect(body).not.toMatch(/\son[a-z]+=/i);
                });

            test("draws one bar per row for each scenario and leaves a gap for a missing value", async () => {
                const rows = hours("2026-11-11", 4).map((interval, index) => ({
                    ...interval,
                    mwh: [1, null, 2, 3][index],
                    affected_mwh: [0.5, 1, null, 3][index],
                }));
                const body = await savedPage(
                    plantAddress("forecast", "2026-11-11"),
                    copy({
                        days: [
                            forecastDay("2026-11-11", {
                                rows,
                                affected: {
                                    status: "outage_over",
                                    total_mwh: 4.5,
                                    partial: false,
                                },
                            }),
                        ],
                    }),
                );
                expect(bars(body, "energy")).toBe(3);
                expect(bars(body, "affected")).toBe(3);
                expect(tableRows(body).map((row) => row.slice(1))).toEqual([
                    ["1.000", "0.500"],
                    ["—", "1.000"],
                    ["2.000", "—"],
                    ["3.000", "3.000"],
                ]);
            });

            test("focus follows local daylight and keeps a recorded value outside it", async () => {
                const date = "2026-11-11";
                const rows = energyRows("2026-11-11T06:00:00Z", [
                    0,
                    0,
                    0,
                    1,
                    null,
                    0,
                    2,
                    0,
                ]);
                const render = (overrides: Row = {}) =>
                    savedPage(
                        plantAddress("forecast", date),
                        copy({
                            days: [forecastDay(date, { rows, ...overrides })],
                        }),
                    );
                const window = {
                    starts_at: "2026-11-11T08:30:00.125Z",
                    ends_at: "2026-11-11T11:00:00Z",
                };
                const body = await render({ daylight_windows: [window] });
                expect(chartEdges(body)).toEqual(["08:00", "13:00"]);
                expect(bars(body, "energy")).toBe(4);
                expect(tableRows(body)).toHaveLength(rows.length);

                const boundary = await render({
                    rows: rows.slice(0, 6),
                    daylight_windows: [
                        { ...window, ends_at: "2026-11-11T11:00:00.000001Z" },
                    ],
                });
                expect(chartEdges(boundary)).toEqual(["08:00", "12:00"]);

                const legacy = await render();
                expect(chartEdges(legacy)).toEqual(["09:00", "13:00"]);
                const malformed = await render({
                    daylight_windows: [
                        { ...window, ends_at: "2026-11-12T11:00:00Z" },
                    ],
                });
                expect(malformed).toBe(legacy);
            });

            test("polar night has no focused chart and keeps the known zeroes in the full day", async () => {
                const date = "2026-12-21";
                const rows = energyRows(
                    "2026-12-20T23:00:00Z",
                    Array.from({ length: 24 }, () => 0),
                );
                const render = (overrides: Row) =>
                    savedPage(
                        plantAddress("forecast", date),
                        copy({
                            days: [
                                forecastDay(date, {
                                    timezone: "Europe/Oslo",
                                    total_mwh: null,
                                    rows,
                                    ...overrides,
                                }),
                            ],
                        }),
                        { now: Date.parse("2026-12-20T12:00:00Z") },
                    );
                const polar = await render({ daylight_windows: [] });
                expect(polar).toContain("No daylight on this plant day.");
                expect(polar).toContain(
                    "All plotted interval values are zero.",
                );
                expect(polar).not.toContain('<div class="focused-chart">');
                expect(polar).toContain(
                    '<details class="full-day">\n<summary>Full-day chart</summary>',
                );
                expect(bars(polar, "energy", true)).toBe(24);
                expect(tableRows(polar)).toHaveLength(24);

                const missing = await render({ rows: [] });
                expect(missing).toContain(
                    "No interval data is saved for this day.",
                );
                expect(missing).not.toContain("No daylight on this plant day.");
                expect(missing).not.toContain("<svg");
            });

            test("an issued forecast marks an outage of unknown impact", async () => {
                const rows = hours("2026-11-11", 2).map((interval) => ({
                    ...interval,
                    mwh: 1,
                    affected_mwh: null,
                }));
                const body = await savedPage(
                    plantAddress("forecast", "2026-11-11"),
                    copy({
                        days: [
                            forecastDay("2026-11-11", {
                                rows,
                                affected: {
                                    status: "unknown_impact",
                                    total_mwh: null,
                                    partial: false,
                                },
                            }),
                        ],
                    }),
                );
                expect(body).toContain(
                    "An outage of unknown effect is not included in the forecast.",
                );
                expect(body).toContain(totalText("Day total", "1.73"));
                expect(body).toContain('<th scope="col">Energy (MWh)</th>');
                expect(body).not.toContain("Without an outage");
            });

            const REASONS: [string, string, string][] = [
                [
                    "configuration_unavailable",
                    "No forecast data for this day.",
                    "Bu gün için tahmin verisi yok.",
                ],
                [
                    "calculation_out_of_range",
                    "This forecast could not be calculated.",
                    "Bu tahmin hesaplanamadı.",
                ],
            ];
            for (const [reason, english, turkish] of REASONS)
                test(`shows the label of ${reason} instead of totals, curve and table`, async () => {
                    for (const [language, label] of [
                        ["en", english],
                        ["tr", turkish],
                    ]) {
                        const body = await savedPage(
                            plantAddress("forecast", "2026-11-11"),
                            copy({
                                holder: holder({ language }),
                                days: [
                                    forecastDay("2026-11-11", {
                                        freshness: "missing",
                                        unavailable_reason: reason,
                                        total_mwh: null,
                                        rows: [],
                                    }),
                                ],
                            }),
                        );
                        expect(body).toContain(`<p class="mark">${label}</p>`);
                        expect(body).not.toMatch(/Day total|Gün toplamı/);
                        expect(body).not.toContain("<svg");
                        expect(body).not.toContain("<table");
                    }
                });

            for (const [language, status, primary, second] of [
                ["en", "outage_over", "Forecast", "If the outage ends"],
                ["en", "outage_goes_on", "Forecast", "If the outage goes on"],
                ["en", "no_outage", "Forecast", "Without an outage"],
                ["tr", "outage_over", "Tahmin", "Kesinti biterse"],
                ["tr", "outage_goes_on", "Tahmin", "Kesinti sürerse"],
                ["tr", "no_outage", "Tahmin", "Kesintisiz"],
            ] as const)
                test(`names ${status} as the live screen does in ${language}`, async () => {
                    const body = await savedPage(
                        plantAddress("forecast", "2026-11-11"),
                        copy({
                            holder: holder({ language }),
                            days: [
                                forecastDay("2026-11-11", {
                                    affected: {
                                        status,
                                        total_mwh: 1,
                                        partial: false,
                                    },
                                }),
                            ],
                        }),
                    );
                    expect.soft(body).not.toContain(`>${status}<`);
                    expect(body).toContain(primary);
                    expect(body).toContain(second);
                });

            test("keeps only the trustworthy forecast on legacy mixed partial-loss and full-stop rows until refreshed", async () => {
                const legacyRows = energyRows(
                    "2026-11-11T09:00:00Z",
                    [117.71, 117.71],
                ).map((row) => ({ ...row, affected_mwh: 0 }));
                const legacyBody = await savedPage(
                    plantAddress("forecast", "2026-11-11"),
                    copy({
                        holder: holder({ language: "tr" }),
                        days: [
                            forecastDay("2026-11-11", {
                                total_mwh: 235.42,
                                assumed_state: {
                                    whole_plant: false,
                                    panels_mwp: 86.79,
                                    station_count: 28,
                                    stations_in_service: 27,
                                    since: null,
                                },
                                affected: {
                                    status: "estimated",
                                    total_mwh: 0,
                                    partial: false,
                                },
                                rows: legacyRows,
                            }),
                        ],
                    }),
                );
                // Totals: only the trustworthy forecast (0,00), never calling 235,42 uninterrupted.
                expect(legacyBody).toContain(totalText("Gün toplamı", "0,00"));
                expect(legacyBody).not.toContain("Kesintisiz");
                expect(legacyBody).not.toContain("235,42");
                // Chart: no second series legend or second bar series.
                expect(legacyBody).not.toContain('class="legend"');
                expect(legacyBody).not.toContain('class="bar affected"');
                expect(legacyBody).toContain('class="zero zero-energy"');
                // Hours table: single energy column with 0,000, never 117,710 from the partial-loss base.
                expect(legacyBody).toContain("Enerji (MWh)");
                expect(legacyBody).toContain('<td class="number">0,000</td>');
                expect(legacyBody).not.toContain("117,71");

                // Once refreshed, the new payload renders both Forecast and If the outage ends.
                const freshRows = energyRows(
                    "2026-11-11T09:00:00Z",
                    [0, 0],
                ).map((row) => ({ ...row, affected_mwh: 122.07 }));
                const freshBody = await savedPage(
                    plantAddress("forecast", "2026-11-11"),
                    copy({
                        holder: holder({ language: "tr" }),
                        days: [
                            forecastDay("2026-11-11", {
                                total_mwh: 0,
                                full_stop: true,
                                affected: {
                                    status: "outage_over",
                                    total_mwh: 244.14,
                                    partial: false,
                                },
                                rows: freshRows,
                            }),
                        ],
                    }),
                );
                expect(freshBody).toContain(totalText("Tahmin", "0,00"));
                expect(freshBody).toContain(
                    totalText("Kesinti biterse", "244,14"),
                );
                expect(freshBody).toContain("122,070");
            });

            test("keeps an unknown outage status and the general stale notice", async () => {
                const body = await savedPage(
                    plantAddress("forecast", "2026-11-11"),
                    copy({
                        days: [
                            forecastDay("2026-11-11", {
                                stale_reason: "unknown_reason",
                                affected: {
                                    status: "assumed",
                                    total_mwh: 1,
                                    partial: true,
                                },
                            }),
                        ],
                    }),
                );
                expect(body).toContain(
                    '<p class="mark">Newer forecast data was not available.</p>',
                );
                expect(body).toContain('<p class="mark">assumed</p>');
                expect(body).toContain(
                    totalText("Without an outage", "1.00", "partial estimate"),
                );
            });

            test("writes an interval of a 23 and of a 25 hour day once each, naming the offset where it changes", async () => {
                const day = (date: string, start: string, count: number) =>
                    forecastDay(date, {
                        timezone: "Europe/Berlin",
                        rows: energyRows(
                            start,
                            Array.from({ length: count }, (_, index) => index),
                        ),
                    });
                const short = await savedPage(
                    plantAddress("forecast", "2026-03-29"),
                    copy({
                        plants: [
                            plant({
                                readOn: "2026-03-30",
                                timezone: "Europe/Berlin",
                            }),
                        ],
                        days: [day("2026-03-29", "2026-03-28T23:00:00Z", 23)],
                    }),
                );
                const long = await savedPage(
                    plantAddress("forecast", "2026-10-25"),
                    copy({
                        plants: [
                            plant({
                                readOn: "2026-10-26",
                                timezone: "Europe/Berlin",
                            }),
                        ],
                        days: [day("2026-10-25", "2026-10-24T22:00:00Z", 25)],
                    }),
                );
                expect(tableRows(short)).toHaveLength(23);
                expect(bars(short, "energy", true)).toBe(23);
                expect(tableRows(short)[2]?.[0]).toBe(
                    "03:00 GMT+2–04:00 GMT+2",
                );
                const labels = tableRows(long).map(([interval]) => interval);
                expect(labels).toHaveLength(25);
                expect(bars(long, "energy", true)).toBe(25);
                expect(new Set(labels).size).toBe(25);
                expect(labels.slice(2, 4)).toEqual([
                    "02:00 GMT+2–02:00 GMT+1",
                    "02:00 GMT+1–03:00 GMT+1",
                ]);
            });

            test("names the offset when it changes at the end of the last interval", async () => {
                const rows = energyRows(
                    "2026-09-05T04:00:00Z",
                    Array.from({ length: 24 }, () => 1),
                );
                const body = await savedPage(
                    plantAddress("forecast", "2026-09-05"),
                    copy({
                        plants: [
                            plant({
                                readOn: "2026-09-06",
                                timezone: "America/Santiago",
                            }),
                        ],
                        days: [
                            forecastDay("2026-09-05", {
                                timezone: "America/Santiago",
                                rows,
                            }),
                        ],
                    }),
                );
                const labels = tableRows(body).map(([interval]) => interval);
                expect(labels[0]).toBe("00:00 GMT-4–01:00 GMT-4");
                expect(labels.at(-1)).toBe("23:00 GMT-4–01:00 GMT-3");
            });
        });

        test.describe("a saved production page", () => {
            test("shows the day's marks and total and keeps invalid readings in the table", async () => {
                const date = "2026-11-09";
                const day = productionDay(date);
                const rows = [
                    ...day.rows,
                    {
                        start: "2026-11-09T12:00:00Z",
                        end: "2026-11-09T13:00:00Z",
                        mwh: 9,
                        quality: "invalid",
                        source: "manual",
                        provisional: false,
                    },
                ];
                const body = await savedPage(
                    plantAddress("production", date),
                    copy({ days: [productionDay(date, { rows })] }),
                );
                expect(body).toContain("<h1><bdi>North field</bdi></h1>");
                expect(body).toContain("Plant local time · UTC");
                expect(body).toContain('<p class="mark">Incomplete day</p>');
                expect(body).toContain(totalText("Day total", "0.75"));
                expect(tableRows(body)).toEqual([
                    ["09:00–10:00", "0.250", "Valid", "UEVM", "—"],
                    [
                        "10:00–11:00",
                        "0.500",
                        "Curtailed",
                        "Real-time",
                        "Provisional",
                    ],
                    ["11:00–12:00", "—", "—", "—", "—"],
                    ["12:00–13:00", "9.000", "Invalid", "Entered", "—"],
                ]);
                expect(body).toContain('aria-current="page">Production');
                expect(body).toContain(
                    "Invalid readings are available in the interval table.",
                );
                expect(bars(body, "energy", true)).toBe(2);
                expect(bars(body, "energy")).toBe(2);
            });

            test("shows a complete day in Turkish", async () => {
                const body = await savedPage(
                    plantAddress("production", "2026-11-09"),
                    copy({
                        holder: holder({ language: "tr" }),
                        days: [productionDay("2026-11-09", { complete: true })],
                    }),
                );
                expect(body).toContain('<p class="mark">Tam gün</p>');
                expect(body).toContain(totalText("Gün toplamı", "0,75"));
                expect(tableRows(body)[1]).toEqual([
                    "10:00–11:00",
                    "0,500",
                    "Kısıtlanmış",
                    "Gerçek zamanlı",
                    "Geçici",
                ]);
            });
        });

        test.describe("the day of a saved page", () => {
            const forecastDays = (...dates: string[]) =>
                dates.map((date) => forecastDay(date));
            const productionDays = (...dates: string[]) =>
                dates.map((date) => productionDay(date));

            test("is the named day when it is held", async () => {
                const body = await savedPage(
                    plantAddress("forecast", "2026-11-09"),
                    copy({ days: forecastDays("2026-11-09", "2026-11-11") }),
                );
                expect(shownDay(body)).toBe("2026-11-09");
            });

            test("is tomorrow for a forecast and yesterday for production when held", async () => {
                expect(
                    shownDay(
                        await savedPage(
                            plantAddress("forecast"),
                            copy({
                                days: forecastDays(
                                    "2026-11-10",
                                    "2026-11-11",
                                    "2026-11-12",
                                ),
                            }),
                        ),
                    ),
                ).toBe("2026-11-11");
                expect(
                    shownDay(
                        await savedPage(
                            plantAddress("production"),
                            copy({
                                days: productionDays(
                                    "2026-11-08",
                                    "2026-11-09",
                                ),
                            }),
                        ),
                    ),
                ).toBe("2026-11-09");
            });

            test("is the held day nearest before the default for a copy that ends before today", async () => {
                expect(
                    shownDay(
                        await savedPage(
                            plantAddress("forecast"),
                            copy({
                                days: forecastDays(
                                    "2026-11-04",
                                    "2026-11-05",
                                    "2026-11-06",
                                ),
                            }),
                        ),
                    ),
                ).toBe("2026-11-06");
            });

            test("is the earliest held day when every held day is later", async () => {
                expect(
                    shownDay(
                        await savedPage(
                            plantAddress("production"),
                            copy({
                                days: productionDays(
                                    "2026-11-12",
                                    "2026-11-13",
                                ),
                            }),
                        ),
                    ),
                ).toBe("2026-11-12");
            });

            test("follows the time zone of the plant's days, not the device's", async () => {
                const days = ["2026-11-11", "2026-11-12", "2026-11-13"].map(
                    (date) =>
                        forecastDay(date, {
                            timezone: "Pacific/Kiritimati",
                            rows: energyRows(`${date}T09:00:00+14:00`, [1]),
                        }),
                );
                expect(
                    shownDay(
                        await savedPage(
                            plantAddress("forecast"),
                            copy({ days }),
                            {
                                now: Date.parse("2026-11-10T15:00:00Z"),
                                zone: "America/Los_Angeles",
                            },
                        ),
                    ),
                ).toBe("2026-11-12");
            });

            test("that is named but not held gives the list of held days", async () => {
                const body = await savedPage(
                    plantAddress("forecast", "2026-11-20"),
                    copy({ days: forecastDays("2026-11-09", "2026-11-11") }),
                );
                expect(body).toContain("This day is not saved on this device.");
                expect(shownDay(body)).toBeUndefined();
                expect(links(body)).toEqual(
                    expect.arrayContaining([
                        [
                            plantAddress("forecast", "2026-11-09"),
                            "November 9, 2026",
                        ],
                        [
                            plantAddress("forecast", "2026-11-11"),
                            "November 11, 2026",
                        ],
                    ]),
                );
            });

            test("is missing for a held plant without saved days of the kind, which says so", async () => {
                const body = await savedPage(plantAddress("production"));
                expect(shownDay(body)).toBeUndefined();
                expect(body).toContain(
                    "No figures of this kind are saved for this plant yet.",
                );
            });
        });

        test.describe("the links of a saved page", () => {
            test("equal the application's addresses of the neighbouring days, the other kind, the saved plants and the removal", async () => {
                const body = await savedPage(
                    plantAddress("forecast", "2026-11-11"),
                    copy({
                        days: ["2026-11-09", "2026-11-11", "2026-11-12"].map(
                            (date) => forecastDay(date),
                        ),
                    }),
                );
                expect(links(body)).toEqual([
                    [routes.entry(), "Saved plants"],
                    ["", "Try again"],
                    [plantAddress("production"), "Production"],
                    [
                        plantAddress("forecast", "2026-11-09"),
                        "Previous saved day",
                    ],
                    [plantAddress("forecast", "2026-11-12"), "Next saved day"],
                    [
                        "/app/?saved=remove",
                        "Remove saved figures from this device",
                    ],
                ]);
            });

            test("leave out the neighbour a first or last held day lacks", async () => {
                const body = await savedPage(
                    plantAddress("production", "2026-11-09"),
                    copy({ days: [productionDay("2026-11-09")] }),
                );
                expect(links(body).map(([, text]) => text)).toEqual([
                    "Saved plants",
                    "Try again",
                    "Forecast",
                    "Remove saved figures from this device",
                ]);
                expect(links(body)[2]?.[0]).toBe(plantAddress("forecast"));
            });
        });

        test.describe("stored text on a saved page", () => {
            test("isolates both names and replaces empty labels in the saved language", async () => {
                for (const [language, name, workspace, heading, company] of [
                    [
                        "en",
                        "North\u001cfield\u202e",
                        "\u0080",
                        "North field",
                        "Workspace",
                    ],
                    ["tr", "\u2066\u0001", "=Delta\u202e", "Santral", "=Delta"],
                ] as const) {
                    const records = () =>
                        copy({
                            holder: holder({ language }),
                            plants: [plant({ name, workspace })],
                        });
                    const detail = await savedPage(plantAddress(), records());
                    const list = await savedPage(routes.entry(), records());
                    for (const body of [detail, list]) {
                        expect(body).toContain(
                            `<bdi>${company}</bdi> (#3) · #5`,
                        );
                        expect(body).not.toContain(name);
                        expect(body).not.toContain(workspace);
                    }
                    expect(detail).toContain(`<h1><bdi>${heading}</bdi></h1>`);
                    expect(detail).toContain(`<title>${heading}: `);
                    expect(list).toContain(
                        `<bdi><a href="${plantAddress()}">${heading}</a></bdi>`,
                    );
                }
            });

            test("is escaped in content and in attributes", async () => {
                const name = '<img src=x>"North" & field';
                const workspace = '<b>"Solar" & Co</b>';
                const code = '<i>"kind" & co</i>';
                const body = await savedPage(
                    plantAddress("forecast", "2026-11-11"),
                    copy({
                        plants: [plant({ name, workspace })],
                        days: [
                            forecastDay("2026-11-11", {
                                affected: {
                                    status: code,
                                    total_mwh: null,
                                    partial: false,
                                },
                            }),
                        ],
                    }),
                );
                const escaped = (value: string) =>
                    value
                        .replaceAll("&", "&amp;")
                        .replaceAll("<", "&lt;")
                        .replaceAll(">", "&gt;")
                        .replaceAll('"', "&quot;");
                for (const value of [name, workspace, code]) {
                    expect(body).not.toContain(value);
                    expect(body).toContain(escaped(value));
                }
                expect(body).toContain(
                    `aria-label="Energy per interval of ${escaped(name)} on`,
                );
                expect(body).toContain(
                    `<title>${escaped(name)}: Forecast | Pyracast</title>`,
                );
                expect(body).not.toMatch(/<(?:img|b|i)[\s>]/);
                const list = await savedPage(
                    routes.entry(),
                    copy({ plants: [plant({ name, workspace })] }),
                );
                expect(list).not.toContain(name);
                expect(list).toContain(`>${escaped(name)}</a>`);
                expect(list).toContain(
                    `<p class="workspace"><bdi>${escaped(workspace)}</bdi> (#3) · #5</p>`,
                );
            });
        });

        test.describe("the notice of the worker with a copy", () => {
            test("lists the saved plants in the holder's language with their read time", async () => {
                const body = await savedPage(
                    routes.entry(),
                    copy({
                        holder: holder({ language: "tr" }),
                        plants: [
                            plant({ name: "Zeta", refreshedAt: NOW - 3 * DAY }),
                            {
                                ...plant(),
                                site: 6,
                                plant: 9,
                                name: "Alpha",
                                refreshedAt: null,
                            },
                        ],
                    }),
                );
                expect(body).toContain('<html lang="tr">');
                expect(body).not.toContain('<section lang="en">');
                expect(body).toContain("<h1>Kayıtlı santraller</h1>");
                expect(body).toContain(
                    "Pyracast'e ulaşılamıyor · Bu cihazda kayıtlı",
                );
                expect(body).not.toContain("davet bağlantısıyla");
                expect(links(body)).toEqual([
                    ["", "Tekrar dene"],
                    [routes.plant(3, 6), "Alpha"],
                    [routes.plant(3, 5), "Zeta"],
                    ["/app/?saved=remove", "Kayıtlı rakamları bu cihazdan sil"],
                ]);
                expect(body).toContain("Henüz sunucudan okunmadı.");
                expect(body).toContain("3 gün önce.");
            });

            test("answers an address that names no held plant", async () => {
                for (const address of [
                    "/app/w/3/",
                    "/app/w/3/plants/6/forecast/",
                    "/app/w/4/plants/5/forecast/",
                    "/app/w/0/plants/5/forecast/",
                    "/app/w/3/plants/5oops/production/",
                    "/app/w/3/plants/5%2Fproduction/",
                    "/app/w/3/plants/05/forecast/",
                    "/app/w/99999999999999999999/plants/5/forecast/",
                    "/app/account/",
                ]) {
                    const body = await savedPage(address);
                    expect(links(body), address).toContainEqual([
                        routes.plant(3, 5),
                        "North field",
                    ]);
                    expect(shownDay(body), address).toBeUndefined();
                }
            });

            test("gives way to a held plant's forecast after its complete site segment", async () => {
                for (const address of [
                    "/app/w/3/plants/5",
                    "/app/w/3/plants/5/",
                    "/app/w/3/plants/5/settings/",
                ]) {
                    const body = await savedPage(
                        address,
                        copy({ days: [forecastDay("2026-11-11")] }),
                    );
                    expect(shownDay(body), address).toBe("2026-11-11");
                }
            });

            test("is the plain notice in the holder's language for a copy without plants", async () => {
                const body = await savedPage(
                    plantAddress("forecast"),
                    copy({ plants: [] }),
                );
                expect(body).toContain('<html lang="en">');
                expect(bothLanguages(body)).toBe(false);
                expect(links(body)).toEqual([["", "Try again"]]);
            });

            test("leaves out a plant record that does not match the format", async () => {
                const body = await savedPage(
                    routes.entry(),
                    copy({
                        plants: [
                            plant(),
                            { ...plant(), site: 6, name: 4 },
                            { ...plant(), site: 7, refreshedAt: "yesterday" },
                            { ...plant(), site: 8, plant: 0 },
                            { ...plant(), site: 9, workspace: undefined },
                            { ...plant(), site: 10, refreshedAt: 1e20 },
                            { ...plant(), site: 11, openedAt: NOW + 0.5 },
                        ],
                    }),
                );
                expect(links(body).map(([href]) => href)).toEqual([
                    "",
                    routes.plant(3, 5),
                    "/app/?saved=remove",
                ]);
            });

            test("leaves out a plant record whose key disagrees with it", async () => {
                const database = copy();
                database.put("plants", plant({ tenant: 4 }), [3, 6, 9]);
                const body = await savedPage(routes.entry(), database);
                expect(links(body).map(([href]) => href)).toEqual([
                    "",
                    routes.plant(3, 5),
                    "/app/?saved=remove",
                ]);
            });

            test("reads the days of the valid plant when a malformed one shares its site", async () => {
                const body = await savedPage(
                    plantAddress("forecast", "2026-11-11"),
                    copy({
                        plants: [{ ...plant(), plant: 1, name: 4 }, plant()],
                        days: [forecastDay("2026-11-11")],
                    }),
                );
                expect(shownDay(body)).toBe("2026-11-11");
            });

            test("leaves out a day stored under a key that disagrees with it and keeps its neighbours", async () => {
                const database = copy({ days: [forecastDay("2026-11-12")] });
                database.put("days", forecastDay("2026-11-11"), [
                    KEY.tenant,
                    KEY.site,
                    KEY.plant,
                    "forecast",
                    "2026-11-10",
                ]);
                for (const date of ["2026-11-10", "2026-11-11"]) {
                    const body = await savedPage(
                        plantAddress("forecast", date),
                        database,
                    );
                    expect(shownDay(body), date).toBeUndefined();
                    expect(heldDates(body), date).toEqual(["2026-11-12"]);
                }
            });

            const forecastRows = (rows: Row[]) =>
                forecastDay("2026-11-11").rows.map((row, index) => ({
                    ...row,
                    ...rows[index],
                }));
            const productionRows = (rows: Row[]) =>
                productionDay("2026-11-11").rows.map((row, index) => ({
                    ...row,
                    ...rows[index],
                }));
            const ruledOut: [string, Row][] = [
                [
                    "with an impossible date in an interval",
                    forecastDay("2026-11-11", {
                        rows: forecastRows([{ start: "2026-11-31T09:00:00Z" }]),
                    }),
                ],
                [
                    "with an interval ending at hour 24",
                    forecastDay("2026-11-11", {
                        rows: forecastRows([
                            {},
                            {},
                            { end: "2026-11-11T24:00:00Z" },
                        ]),
                    }),
                ],
                [
                    "with a reason and figures",
                    forecastDay("2026-11-11", {
                        freshness: "missing",
                        unavailable_reason: "forecast_unavailable",
                    }),
                ],
                [
                    "with negative energy",
                    forecastDay("2026-11-11", {
                        rows: forecastRows([{ mwh: -0.5 }]),
                    }),
                ],
                [
                    "with negative energy with outages",
                    forecastDay("2026-11-11", {
                        rows: forecastRows([{}, { affected_mwh: -1 }]),
                    }),
                ],
                [
                    "with an interval that ends before it starts",
                    forecastDay("2026-11-11", {
                        rows: forecastRows([{ end: "2026-11-11T08:00:00Z" }]),
                    }),
                ],
                [
                    "with milliseconds in an interval time",
                    forecastDay("2026-11-11", {
                        rows: forecastRows([
                            { start: "2026-11-11T09:00:00.000Z" },
                        ]),
                    }),
                ],
                [
                    "with intervals that overlap by less than a millisecond",
                    forecastDay("2026-11-11", {
                        rows: forecastRows([
                            { end: "2026-11-11T10:00:00.000900Z" },
                            { start: "2026-11-11T10:00:00.000100Z" },
                        ]),
                    }),
                ],
                [
                    "with an interval time without seconds",
                    forecastDay("2026-11-11", {
                        rows: forecastRows([{ start: "2026-11-11T09:00Z" }]),
                    }),
                ],
                [
                    "with a fraction of a second in a production interval",
                    productionDay("2026-11-11", {
                        rows: productionRows([
                            {},
                            {},
                            { end: "2026-11-11T12:00:00.5Z" },
                        ]),
                    }),
                ],
                [
                    "with energy with outages but no outage scenario",
                    forecastDay("2026-11-11", {
                        rows: forecastRows([{ affected_mwh: 1000 }]),
                    }),
                ],
                [
                    "with forecast intervals none of which has a figure",
                    forecastDay("2026-11-11", {
                        total_mwh: null,
                        rows: forecastRows([{ mwh: null }, { mwh: null }]),
                    }),
                ],
                [
                    "with production intervals none of which has a figure",
                    productionDay("2026-11-11", {
                        total_mwh: null,
                        rows: productionRows([]).slice(2),
                    }),
                ],
                [
                    "whose intervals are a hole",
                    forecastDay("2026-11-11", { rows: new Array(1) }),
                ],
                [
                    "with a hole after its forecast intervals",
                    forecastDay("2026-11-11", {
                        rows: Object.assign(forecastRows([]), { length: 4 }),
                    }),
                ],
                [
                    "with a hole in the sources of an interval",
                    forecastDay("2026-11-11", {
                        rows: forecastRows([
                            {
                                sources: Object.assign(["forecast"], {
                                    length: 2,
                                }),
                            },
                        ]),
                    }),
                ],
                [
                    "with a hole after its production intervals",
                    productionDay("2026-11-11", {
                        rows: Object.assign(productionRows([]), { length: 4 }),
                    }),
                ],
                [
                    "with an interval on the next date",
                    forecastDay("2026-11-11", {
                        rows: forecastRows([
                            {},
                            {},
                            {
                                start: "2026-11-12T09:00:00Z",
                                end: "2026-11-12T10:00:00Z",
                            },
                        ]),
                    }),
                ],
                [
                    "with an interval that ends after the local midnight",
                    forecastDay("2026-11-11", {
                        timezone: "Asia/Tokyo",
                        rows: energyRows("2026-11-11T14:00:00Z", [1, 1]),
                    }),
                ],
                [
                    "with production intervals on another local date",
                    productionDay("2026-11-11", {
                        timezone: "Pacific/Kiritimati",
                    }),
                ],
                [
                    "with intervals in reverse order",
                    forecastDay("2026-11-11", {
                        rows: forecastRows([]).reverse(),
                    }),
                ],
                [
                    "with sources on a day that is not mixed",
                    forecastDay("2026-11-11", {
                        rows: forecastRows([{ sources: ["forecast"] }]),
                    }),
                ],
                [
                    "with production marks on a missing value",
                    productionDay("2026-11-11", {
                        rows: productionRows([
                            {},
                            {},
                            { quality: "valid", provisional: true },
                        ]),
                    }),
                ],
                [
                    "with a production value without its quality",
                    productionDay("2026-11-11", {
                        rows: productionRows([{ quality: null }]),
                    }),
                ],
                [
                    "with negative production",
                    productionDay("2026-11-11", {
                        rows: productionRows([{ mwh: -0.25 }]),
                    }),
                ],
            ];
            for (const [name, day] of ruledOut)
                test(`leaves out a day ${name} and keeps its neighbours`, async () => {
                    const kind = day.kind as "forecast" | "production";
                    const neighbour =
                        kind === "forecast"
                            ? forecastDay("2026-11-12")
                            : productionDay("2026-11-12");
                    const body = await savedPage(
                        plantAddress(kind, "2026-11-11"),
                        copy({ days: [day, neighbour] }),
                    );
                    expect(shownDay(body)).toBeUndefined();
                    expect(heldDates(body)).toEqual(["2026-11-12"]);
                });

            test("does not show a day record that does not match the format", async () => {
                const missing: Row = forecastDay("2026-11-11");
                delete missing.freshness;
                const broken = [
                    missing,
                    forecastDay("2026-11-11", { total_mwh: "1" }),
                    forecastDay("2026-11-11", { rows: [{ start: "soon" }] }),
                    forecastDay("2026-11-11", { timezone: "Mars/Olympus" }),
                    forecastDay("2026-11-11", { kind: "production" }),
                    forecastDay("2026-11-11", {
                        affected: { status: "estimated" },
                    }),
                    forecastDay("2026-11-11", {
                        rows: energyRows(
                            "2026-11-11T00:00:00Z",
                            Array.from({ length: 105 }, () => 1),
                            HOUR / 6,
                        ),
                    }),
                ];
                for (const day of broken) {
                    const body = await savedPage(
                        plantAddress("forecast", "2026-11-11"),
                        copy({ days: [day] }),
                    );
                    expect(
                        shownDay(body),
                        JSON.stringify(day).slice(0, 80),
                    ).toBeUndefined();
                    expect(body).toContain(
                        "No figures of this kind are saved for this plant yet.",
                    );
                }
            });

            test("shows the days of a days-read answer as the backend emits them", async () => {
                const answer: DaysAnswer = {
                    workspace_name: "Solar Co",
                    tenant_id: KEY.tenant,
                    region_id: KEY.site,
                    plant_id: KEY.plant,
                    name: "North field",
                    today: "2026-11-11",
                    timezone: "Europe/Istanbul",
                    display_units: defaultDisplayUnits,
                    forecast: [
                        {
                            date: "2026-11-12",
                            timezone: "Europe/Istanbul",
                            freshness: "fresh",
                            stale_reason: null,
                            unavailable_reason: null,
                            issue: forecastIssue,
                            updated_at: null,
                            calculated_afterwards: false,
                            rule: "latest",
                            forecast_basis: null,
                            assumed_state: null,
                            total_mwh: 1.5,
                            partial: false,
                            affected: null,
                            rows: energyRows(
                                "2026-11-11T21:00:00Z",
                                Array.from({ length: 24 }, (_, hour) =>
                                    hour === 12 ? 1.5 : 0,
                                ),
                            ),
                        },
                    ],
                    production: [
                        {
                            date: "2026-11-10",
                            timezone: "Europe/Istanbul",
                            total_mwh: 0.5,
                            complete: false,
                            rows: intervals("2026-11-09T21:00:00Z", 24).map(
                                (interval, hour) =>
                                    hour === 12
                                        ? {
                                              ...interval,
                                              mwh: 0.5,
                                              quality: "valid",
                                              source: "epias",
                                              provisional: false,
                                          }
                                        : {
                                              ...interval,
                                              mwh: null,
                                              quality: null,
                                              source: null,
                                              provisional: null,
                                          },
                            ),
                        },
                    ],
                };
                const database = copy({
                    days: [
                        ...answer.forecast.map((day) => ({
                            ...KEY,
                            kind: "forecast",
                            ...day,
                        })),
                        ...answer.production.map((day) => ({
                            ...KEY,
                            kind: "production",
                            ...day,
                        })),
                    ],
                });
                const forecast = await savedPage(
                    plantAddress("forecast", "2026-11-12"),
                    database,
                );
                expect(shownDay(forecast)).toBe("2026-11-12");
                expect(tableRows(forecast)).toHaveLength(24);
                const production = await savedPage(
                    plantAddress("production", "2026-11-10"),
                    database,
                );
                expect(shownDay(production)).toBe("2026-11-10");
                expect(tableRows(production)).toHaveLength(24);
            });

            test("shows a day of the most rows a local day has", async () => {
                const rows = energyRows(
                    "2026-10-24T22:00:00Z",
                    Array.from({ length: 104 }, () => 1),
                    HOUR / 4,
                );
                const body = await savedPage(
                    plantAddress("forecast", "2026-10-25"),
                    copy({
                        plants: [
                            plant({
                                readOn: "2026-10-26",
                                timezone: "Antarctica/Troll",
                            }),
                        ],
                        days: [
                            forecastDay("2026-10-25", {
                                timezone: "Antarctica/Troll",
                                rows,
                            }),
                        ],
                    }),
                );
                expect(tableRows(body)).toHaveLength(104);
            });

            test("shows a day at the edge of each rule of the format", async () => {
                const edges: Row[] = [
                    forecastDay("2026-11-11", {
                        total_mwh: 2,
                        rows: energyRows("2026-11-11T09:00:00Z", [
                            null,
                            2,
                            null,
                        ]),
                    }),
                    forecastDay("2026-11-11", {
                        affected: {
                            status: "estimated",
                            total_mwh: 1000,
                            partial: false,
                        },
                        rows: forecastDay("2026-11-11").rows.map((row) => ({
                            ...row,
                            affected_mwh: 1000,
                        })),
                    }),
                    forecastDay("2026-11-11", {
                        timezone: "Asia/Tokyo",
                        rows: energyRows("2026-11-10T15:00:00Z", [1, 1]).concat(
                            energyRows("2026-11-11T14:00:00Z", [1]),
                        ),
                    }),
                    forecastDay("2026-11-11", {
                        timezone: "Europe/Istanbul",
                        rows: [
                            {
                                start: "2026-11-11T12:00:00+03:00",
                                end: "2026-11-11T13:00:00+03:00",
                                mwh: 1,
                                affected_mwh: null,
                            },
                        ],
                    }),
                    productionDay("2026-11-11", {
                        total_mwh: 0.25,
                        rows: productionDay("2026-11-11").rows.map(
                            (row, index) =>
                                index === 0
                                    ? row
                                    : {
                                          ...row,
                                          mwh: null,
                                          quality: null,
                                          source: null,
                                          provisional: null,
                                      },
                        ),
                    }),
                ];
                for (const day of edges) {
                    const body = await savedPage(
                        plantAddress(
                            day.kind as "forecast" | "production",
                            "2026-11-11",
                        ),
                        copy({ days: [day] }),
                    );
                    expect(
                        shownDay(body),
                        JSON.stringify(day).slice(0, 120),
                    ).toBe("2026-11-11");
                }
            });
        });

        test.describe("the notice without a copy that can be shown", () => {
            test("appears without a database and creates none", async () => {
                const database = savedDatabase();
                expectNotice(await savedPage(plantAddress(), database));
                expect(database.opens).toEqual(["pyracast-saved"]);
                expect(database.exists()).toBe(false);
            });

            test("appears for another format number", async () => {
                const database = savedDatabase({
                    version: 2,
                    records: { holder: holder(), plants: [plant()] },
                });
                expectNotice(await savedPage(plantAddress(), database));
                expect(database.transactions).toEqual([]);
                expect(database.openConnections()).toBe(0);
            });

            test("appears for a missing or malformed holder", async () => {
                for (const value of [
                    undefined,
                    holder({ language: "de" }),
                    holder({ removal: "short" }),
                    holder({ confirmedAt: null }),
                    "holder",
                ])
                    expectNotice(
                        await savedPage(
                            plantAddress(),
                            copy({ holder: value }),
                        ),
                    );
            });

            test("appears for a holder time no date can represent, and the copy stays", async () => {
                for (const value of [
                    holder({ confirmedAt: 1e20 }),
                    holder({ confirmedAt: -1e20 }),
                    holder({ confirmedAt: NOW - DAY + 0.5 }),
                    holder({ retryAt: 1e20 }),
                ]) {
                    const database = copy({
                        holder: value,
                        days: [forecastDay("2026-11-11")],
                    });
                    expectNotice(await savedPage(plantAddress(), database));
                    expect(database.plants()).toHaveLength(1);
                    expect(database.days()).toHaveLength(1);
                    expect(database.transactions).toEqual([
                        "readonly holder,plants,days",
                    ]);
                }
            });

            test("appears within the read limit when the database never answers", async () => {
                const delays: number[] = [];
                const body = await savedPage(
                    plantAddress(),
                    savedDatabase({ answers: false }),
                    {
                        setTimeout: (run, delay) => {
                            delays.push(delay);
                            run();
                        },
                    },
                );
                expectNotice(body);
                expect(delays).toEqual([3000]);
            });

            for (const [stage, event] of [
                ["open", "opens"],
                ["readonly", "is read"],
            ] as const)
                test(`appears when the copy ${event} after the read limit before the limit's timer has run`, async () => {
                    const database = copy({
                        days: [forecastDay("2026-11-11")],
                    });
                    const ticks = clock(0);
                    const late = database.pause(stage);
                    const answer = visit(
                        savedWorker(database, {
                            ...manualTimers(),
                            monotonic: ticks.now,
                        }),
                        plantAddress("forecast", "2026-11-11"),
                    );
                    await late.reached;
                    ticks.advance(3000);
                    late.release();
                    expectNotice(await (await answer).text());
                    await database.idle();
                    expect(database.transactions).toEqual(
                        stage === "open" ? [] : ["readonly holder,plants,days"],
                    );
                    expect(database.plants()).toHaveLength(1);
                });

            test("appears when reading the copy fails", async () => {
                const database = copy();
                database.indexedDB.open = () => {
                    throw new DOMException("denied", "SecurityError");
                };
                expectNotice(await savedPage(plantAddress(), database));
            });

            test("is in the holder's language for an inactive copy and changes nothing", async () => {
                const database = copy({
                    holder: holder({ active: false, language: "tr" }),
                    days: [forecastDay("2026-11-11")],
                });
                const body = await savedPage(
                    plantAddress("forecast", "2026-11-11"),
                    database,
                );
                expect(body).toContain('<html lang="tr">');
                expect(links(body)).toEqual([["", "Tekrar dene"]]);
                expect(database.plants()).toHaveLength(1);
                expect(database.transactions).toEqual([
                    "readonly holder,plants,days",
                ]);
            });

            for (const { name, marks, shown } of refusalCases(7, "tag-1"))
                test(`${shown ? "does not appear" : "appears"} for an active copy ${name}, and the copy stays`, async () => {
                    const database = copy({
                        marks,
                        days: [forecastDay("2026-11-11")],
                    });
                    const body = await savedPage(
                        plantAddress("forecast", "2026-11-11"),
                        database,
                    );
                    expect(
                        body.includes("<h1><bdi>North field</bdi></h1>"),
                    ).toBe(shown);
                    expect(database.plants()).toHaveLength(1);
                    expect(database.days()).toHaveLength(1);
                });
        });

        test.describe("a copy outside its 90 days", () => {
            for (const [name, confirmedAt] of [
                ["more than 90 days old", NOW - 90 * DAY - 1],
                ["more than a day ahead of the clock", NOW + DAY + 1],
            ] as const)
                test(`is emptied when ${name} and the notice says so once`, async () => {
                    const database = copy({
                        holder: holder({ confirmedAt }),
                        days: [forecastDay("2026-11-11")],
                    });
                    const first = await savedPage(
                        plantAddress("forecast", "2026-11-11"),
                        database,
                    );
                    expect(first).toContain(EXPIRED);
                    expect(first).not.toContain("North field");
                    expect(database.plants()).toEqual([]);
                    expect(database.days()).toEqual([]);
                    expect(database.holder()).toEqual(holder({ confirmedAt }));
                    const second = await savedPage(
                        plantAddress("forecast", "2026-11-11"),
                        database,
                    );
                    expect(second).not.toContain("were removed");
                    expect(links(second)).toEqual([["", "Try again"]]);
                });

            test("is shown up to its last day", async () => {
                const body = await savedPage(
                    plantAddress("forecast", "2026-11-11"),
                    copy({
                        holder: holder({ confirmedAt: NOW - 90 * DAY }),
                        days: [forecastDay("2026-11-11")],
                    }),
                );
                expect(shownDay(body)).toBe("2026-11-11");
            });

            test("is not shown when it passes its last day while it is read", async () => {
                const database = copy({
                    holder: holder({ confirmedAt: NOW - 90 * DAY }),
                    days: [forecastDay("2026-11-11")],
                });
                const time = clock(NOW);
                const read = database.pause("readonly");
                const answer = visit(
                    savedWorker(database, { now: time.now }),
                    plantAddress("forecast", "2026-11-11"),
                );
                await read.reached;
                time.advance(200);
                read.release();
                const body = await (await answer).text();
                expect(body).toContain(EXPIRED);
                expect(body).not.toContain("North field");
                expect(database.plants()).toEqual([]);
                expect(database.days()).toEqual([]);
            });

            test("is not emptied when it comes within a day of the clock while it is read", async () => {
                const database = copy({
                    holder: holder({ confirmedAt: NOW + DAY + 1 }),
                    days: [forecastDay("2026-11-11")],
                });
                const time = clock(NOW);
                const read = database.pause("readonly");
                const answer = visit(
                    savedWorker(database, { now: time.now }),
                    plantAddress("forecast", "2026-11-11"),
                );
                await read.reached;
                time.advance(2);
                read.release();
                const body = await (await answer).text();
                expect(shownDay(body)).toBe("2026-11-11");
                expect(database.plants()).toHaveLength(1);
                expect(database.days()).toHaveLength(1);
                expect(database.transactions).toEqual([
                    "readonly holder,plants,days",
                ]);
            });

            test("is not emptied when it comes within a day of the clock before the removal starts", async () => {
                const database = copy({
                    holder: holder({ confirmedAt: NOW + DAY + 1 }),
                    days: [forecastDay("2026-11-11")],
                });
                const time = clock(NOW);
                const write = database.pause("readwrite");
                const answer = visit(
                    savedWorker(database, { now: time.now }),
                    plantAddress("forecast", "2026-11-11"),
                );
                await write.reached;
                time.advance(2);
                write.release();
                const body = await (await answer).text();
                expect(body).not.toContain(EXPIRED);
                expect(shownDay(body)).toBe("2026-11-11");
                expect(database.plants()).toHaveLength(1);
                expect(database.days()).toHaveLength(1);
            });

            test("says so once when two navigations overlap", async () => {
                const confirmedAt = NOW - 91 * DAY;
                const database = copy({
                    holder: holder({ confirmedAt }),
                    days: [forecastDay("2026-11-11")],
                });
                const reads = [
                    database.pause("readonly"),
                    database.pause("readonly", 1),
                ];
                const worker = savedWorker(database);
                const answers = [1, 2].map(() =>
                    visit(worker, plantAddress("forecast", "2026-11-11")),
                );
                await reads[1]!.created;
                for (const read of reads) read.release();
                const bodies = await Promise.all(
                    answers.map(async (answer) => (await answer).text()),
                );
                expect(
                    bodies.filter((body) => body.includes(EXPIRED)),
                ).toHaveLength(1);
                expect(
                    bodies.some((body) => body.includes("North field")),
                ).toBe(false);
                expect(database.transactions).toEqual([
                    "readonly holder,plants,days",
                    "readonly holder,plants,days",
                    "readwrite holder,plants,days",
                    "readwrite holder,plants,days",
                ]);
                expect(database.plants()).toEqual([]);
                expect(database.holder()).toEqual(holder({ confirmedAt }));
            });

            test("is not emptied when the holder was confirmed again before the removal", async () => {
                const database = copy({
                    holder: holder({ confirmedAt: NOW - 91 * DAY }),
                    days: [forecastDay("2026-11-11")],
                });
                const write = database.pause("readwrite");
                const answer = visit(
                    savedWorker(database),
                    plantAddress("forecast", "2026-11-11"),
                );
                await write.reached;
                database.replace({
                    holder: holder(),
                    plants: [plant()],
                    days: [forecastDay("2026-11-11", { total_mwh: 4.2 })],
                });
                write.release();
                const body = await (await answer).text();
                expect(body).not.toContain(EXPIRED);
                expect(shownDay(body)).toBe("2026-11-11");
                expect(body).toContain(totalText("Day total", "4.20"));
                expect(body).not.toContain(totalText("Day total", "1.73"));
                expect(database.plants()).toHaveLength(1);
                expect(database.days()).toHaveLength(1);
            });
        });

        test.describe("a removal that does not finish", () => {
            const REMOVALS = [
                {
                    name: "the expiry",
                    address: plantAddress("forecast", "2026-11-11"),
                    holder: holder({ confirmedAt: NOW - 91 * DAY }),
                },
                {
                    name: "the removal",
                    address: `/app/?saved=remove&token=${TOKEN}`,
                    holder: holder(),
                },
            ];
            const held = (stored: Row) =>
                copy({ holder: stored, days: [forecastDay("2026-11-11")] });
            const expectKept = async (database: SavedDatabase, stored: Row) => {
                await database.idle();
                expect(database.plants()).toHaveLength(1);
                expect(database.days()).toHaveLength(1);
                expect(database.holder()).toEqual(stored);
                expect(database.openConnections()).toBe(0);
            };

            for (const removal of REMOVALS) {
                test(`answers the notice and keeps the copy when ${removal.name} aborts`, async () => {
                    const database = held(removal.holder);
                    const write = database.pause("readwrite");
                    const answer = visit(
                        savedWorker(database),
                        removal.address,
                    );
                    await write.reached;
                    write.fail();
                    expectNotice(await (await answer).text());
                    await expectKept(database, removal.holder);
                });

                test(`answers the notice at the limit and writes nothing later when ${removal.name} has not started`, async () => {
                    const database = held(removal.holder);
                    const timers = manualTimers();
                    const write = database.pause("readwrite");
                    const answer = visit(
                        savedWorker(database, timers),
                        removal.address,
                    );
                    await write.reached;
                    timers.fire();
                    expectNotice(await (await answer).text());
                    write.release();
                    await expectKept(database, removal.holder);
                });

                test(`answers the notice at the limit and closes a connection opened later when ${removal.name} waits for the copy`, async () => {
                    const database = held(removal.holder);
                    const timers = manualTimers();
                    const opening = database.pause("open", 1);
                    const answer = visit(
                        savedWorker(database, timers),
                        removal.address,
                    );
                    await opening.reached;
                    timers.fire();
                    expectNotice(await (await answer).text());
                    opening.release();
                    await expectKept(database, removal.holder);
                    expect(database.transactions).not.toContain(
                        "readwrite holder,plants,days",
                    );
                });

                test(`answers the notice and writes nothing when ${removal.name} gets the copy after its limit before the limit's timer has run`, async () => {
                    const database = held(removal.holder);
                    const ticks = clock(0);
                    const opening = database.pause("open", 1);
                    const answer = visit(
                        savedWorker(database, {
                            ...manualTimers(),
                            monotonic: ticks.now,
                        }),
                        removal.address,
                    );
                    await opening.reached;
                    ticks.advance(3000);
                    opening.release();
                    expectNotice(await (await answer).text());
                    await expectKept(database, removal.holder);
                    expect(database.transactions).not.toContain(
                        "readwrite holder,plants,days",
                    );
                });

                test(`answers the notice and writes nothing when ${removal.name} starts after its limit before the limit's timer has run`, async () => {
                    const database = held(removal.holder);
                    const ticks = clock(0);
                    const write = database.pause("readwrite");
                    const answer = visit(
                        savedWorker(database, {
                            ...manualTimers(),
                            monotonic: ticks.now,
                        }),
                        removal.address,
                    );
                    await write.reached;
                    ticks.advance(3000);
                    write.release();
                    expectNotice(await (await answer).text());
                    await expectKept(database, removal.holder);
                });
            }
        });

        test.describe("the removal on a saved page", () => {
            test("asks for a confirmation whose link carries the copy's token", async () => {
                const database = copy({ days: [forecastDay("2026-11-11")] });
                const body = await savedPage("/app/?saved=remove", database);
                expect(body).toContain(
                    "<h2>Remove saved figures from this device?</h2>",
                );
                expect(body).toContain(
                    `<a href="/app/?saved=remove&amp;token=${TOKEN}">Remove saved figures</a>`,
                );
                expect(links(body)).toContainEqual([
                    "/app/",
                    "Keep the saved figures",
                ]);
                expect(database.plants()).toHaveLength(1);
            });

            test("with the stored token empties the copy and says so", async () => {
                const database = copy({ days: [forecastDay("2026-11-11")] });
                const body = await savedPage(
                    `/app/?saved=remove&token=${TOKEN}`,
                    database,
                );
                expect(body).toContain(`<p>${REMOVED}</p>`);
                expect(links(body)).toEqual([["", "Try again"]]);
                expect(database.plants()).toEqual([]);
                expect(database.days()).toEqual([]);
                expect(database.holder()).toEqual(holder({ active: false }));
                const after = await savedPage(
                    plantAddress("forecast", "2026-11-11"),
                    database,
                );
                expect(after).not.toContain("Plant day");
            });

            test("with the stored token a second time says nothing was removed and writes nothing", async () => {
                const database = copy({ days: [forecastDay("2026-11-11")] });
                const address = `/app/?saved=remove&token=${TOKEN}`;
                await savedPage(address, database);
                const written = database.transactions.length;
                const again = await savedPage(address, database);
                expect(again).not.toContain(REMOVED);
                expect(links(again)).toEqual([["", "Try again"]]);
                expect(database.transactions.slice(written)).toEqual([
                    "readonly holder,plants,days",
                ]);
            });

            test("says so once when two navigations with the stored token overlap", async () => {
                const database = copy({ days: [forecastDay("2026-11-11")] });
                const reads = [
                    database.pause("readonly"),
                    database.pause("readonly", 1),
                ];
                const worker = savedWorker(database);
                const answers = [1, 2].map(() =>
                    visit(worker, `/app/?saved=remove&token=${TOKEN}`),
                );
                await reads[1]!.created;
                for (const read of reads) read.release();
                const bodies = await Promise.all(
                    answers.map(async (answer) => (await answer).text()),
                );
                expect(
                    bodies.filter((body) => body.includes(REMOVED)),
                ).toHaveLength(1);
                expect(
                    bodies.some((body) => body.includes("North field")),
                ).toBe(false);
                expect(database.plants()).toEqual([]);
                expect(database.holder()).toEqual(holder({ active: false }));
            });

            test("shows the copy of another holder met by the removal instead of removing it", async () => {
                const database = copy({ days: [forecastDay("2026-11-11")] });
                const other = holder({
                    user: 9,
                    language: "tr",
                    removal: "f".repeat(32),
                });
                const write = database.pause("readwrite");
                const answer = visit(
                    savedWorker(database),
                    `/app/?saved=remove&token=${TOKEN}`,
                );
                await write.reached;
                database.replace({
                    holder: other,
                    plants: [plant({ site: 6, plant: 9, name: "South field" })],
                });
                write.release();
                const body = await (await answer).text();
                expect(body).toContain('<html lang="tr">');
                expect(body).not.toContain("silindi");
                expect(links(body)).toContainEqual([
                    routes.plant(3, 6),
                    "South field",
                ]);
                expect(body).not.toContain("North field");
                expect(database.plants()).toEqual([
                    plant({ site: 6, plant: 9, name: "South field" }),
                ]);
                expect(database.holder()).toEqual(other);
            });

            test("accepts a stored token in capital hex and compares the given one exactly", async () => {
                const upper = TOKEN.toUpperCase();
                const database = copy({
                    holder: holder({ removal: upper }),
                    days: [forecastDay("2026-11-11")],
                });
                expect(
                    shownDay(
                        await savedPage(
                            plantAddress("forecast", "2026-11-11"),
                            database,
                        ),
                    ),
                ).toBe("2026-11-11");
                expect(
                    await savedPage("/app/?saved=remove", database),
                ).toContain(`token=${upper}"`);
                await savedPage(`/app/?saved=remove&token=${TOKEN}`, database);
                expect(database.plants()).toHaveLength(1);
                expect(
                    await savedPage(
                        `/app/?saved=remove&token=${upper}`,
                        database,
                    ),
                ).toContain(REMOVED);
                expect(database.plants()).toEqual([]);
            });

            test("with another token removes nothing", async () => {
                for (const token of ["", TOKEN.toUpperCase(), "f".repeat(32)]) {
                    const database = copy({
                        days: [forecastDay("2026-11-11")],
                    });
                    const body = await savedPage(
                        `/app/?saved=remove&token=${token}`,
                        database,
                    );
                    expect(body).not.toContain("were removed");
                    expect(database.plants()).toHaveLength(1);
                    expect(database.days()).toHaveLength(1);
                    expect(database.holder()).toEqual(holder());
                    expect(database.transactions).toEqual([
                        "readonly holder,plants,days",
                    ]);
                }
            });
        });

        test("the worker does not open the copy when the navigation is answered, whatever the status", async () => {
            for (const status of [200, 404, 500, 503]) {
                const database = copy();
                const worker = loadScript("../public/app/sw.js", { database });
                const served = new Response("served", { status });
                worker.answerWith(() => Promise.resolve(served));
                const { answer } = await worker.navigate({
                    url: `${ORIGIN}${plantAddress()}`,
                });
                expect(answer).toBe(served);
                const preloaded = await worker.navigate({
                    url: `${ORIGIN}${plantAddress()}`,
                    preloadResponse: Promise.resolve(
                        new Response("", { status }),
                    ),
                });
                expect(preloaded.answer?.status).toBe(status);
                expect(database.opens).toEqual([]);
            }
        });

        test("the worker closes every connection it opens", async () => {
            const database = copy({ days: [forecastDay("2026-11-11")] });
            await savedPage(plantAddress("forecast", "2026-11-11"), database);
            await savedPage(`/app/?saved=remove&token=${TOKEN}`, database);
            expect(database.opens).toHaveLength(3);
            expect(database.openConnections()).toBe(0);
        });

        test("renders an 800 kW unlicensed plant in whole kWh for Forecast (normal & outage) and Production in EN and TR", async () => {
            for (const language of ["en", "tr"] as const) {
                const tr = language === "tr";
                const fDay = forecastDay("2026-11-11", {
                    total_mwh: 2.1234,
                    affected: {
                        status: "outage_over",
                        total_mwh: 3.4567,
                        partial: false,
                    },
                    rows: hours("2026-11-11", 3).map((interval, index) => ({
                        ...interval,
                        mwh: [0.3212, 0.25, null][index],
                        affected_mwh: [0.6424, 0.5, null][index],
                    })),
                });
                const pDay = productionDay("2026-11-10", {
                    total_mwh: 3.4567,
                    rows: hours("2026-11-10", 3).map((interval, index) => ({
                        ...interval,
                        mwh: [0.6424, 0.5, null][index],
                        quality: ["valid", "curtailed", null][index],
                        source: ["epias", "manual", null][index],
                        provisional: [false, true, null][index],
                    })),
                });
                const database = copy({
                    holder: holder({ language }),
                    plants: [plant({ displayUnits: unlicensed800KwUnits })],
                    days: [fDay, pDay],
                });
                const forecastHtml = await savedPage(
                    plantAddress("forecast", "2026-11-11"),
                    database,
                );
                expect(forecastHtml).toContain(
                    tr ? "3.457 <span>kWh</span>" : "3,457 <span>kWh</span>",
                );
                expect(forecastHtml).toContain(
                    tr ? "2.123 <span>kWh</span>" : "2,123 <span>kWh</span>",
                );
                expect(forecastHtml).toContain(
                    tr ? "Tahmin (kWh)" : "Forecast (kWh)",
                );
                expect(forecastHtml).toContain(
                    tr ? "Kesinti biterse (kWh)" : "If the outage ends (kWh)",
                );
                expect(forecastHtml).toContain(
                    tr
                        ? "Aralık başına enerji (kWh)"
                        : "Energy per interval (kWh)",
                );
                expect(forecastHtml).toContain('<td class="number">642</td>');
                expect(forecastHtml).toContain('<td class="number">321</td>');
                expect(forecastHtml).not.toContain("MWh");

                const prodHtml = await savedPage(
                    plantAddress("production", "2026-11-10"),
                    database,
                );
                expect(prodHtml).toContain(
                    tr ? "3.457 <span>kWh</span>" : "3,457 <span>kWh</span>",
                );
                expect(prodHtml).toContain(
                    tr ? "Enerji (kWh)" : "Energy (kWh)",
                );
                expect(prodHtml).toContain('<td class="number">642</td>');
                expect(prodHtml).not.toContain("MWh");
            }
        });

        test("never guesses MWh for a legacy pre-SP1 saved plant missing displayUnits", async () => {
            const legacy = plant();
            delete (legacy as Record<string, unknown>).displayUnits;
            const database = copy({
                plants: [legacy],
                days: [forecastDay("2026-11-11", { total_mwh: 3.4567 })],
            });
            const body = await savedPage(
                plantAddress("forecast", "2026-11-11"),
                database,
            );
            expect(body).toContain("Pyracast cannot be reached");
            expect(body).not.toContain("MWh");
            expect(body).not.toContain("3.457");
            expect(body).not.toContain("1.735");
        });
    });

test.describe("the in-memory saved database", () => {
    type Transaction = {
        abort: () => void;
        oncomplete: (() => void) | null;
        onabort: (() => void) | null;
    };
    type Connection = {
        transaction: (names: string[], mode: "readwrite") => Transaction;
        close: () => void;
    };

    test("starts a transaction only after the one holding the lock ends when a queued one was aborted before its turn", async () => {
        const database = copy();
        const third = database.pause("readwrite", 2);
        const request = database.indexedDB.open("pyracast-saved");
        const connection = await new Promise<Connection>((resolve) => {
            request.onsuccess = () => resolve(request.result as Connection);
        });
        const order: string[] = [];
        const write = (name: string) => {
            const transaction = connection.transaction(["plants"], "readwrite");
            transaction.oncomplete = () => order.push(name);
            transaction.onabort = () => order.push(`${name} aborted`);
            return transaction;
        };
        const first = write("A");
        const second = write("B");
        write("C");
        write("D");
        first.oncomplete = () => {
            order.push("A");
            second.abort();
        };
        await third.reached;
        third.release();
        connection.close();
        await database.idle();
        expect(order).toEqual(["A", "B aborted", "C", "D"]);
    });
});

test("a saved forecast names the workspace and its measured history", async () => {
    for (const language of ["en", "tr"]) {
        const date = "2026-11-11";
        const body = await savedPage(
            plantAddress("forecast", date),
            copy({
                holder: holder({ language }),
                days: [
                    forecastDay(date, {
                        assumed_state: {
                            panels_mwp: 90,
                            whole_plant: true,
                            stations_in_service: null,
                            station_count: null,
                            since: null,
                        },
                        forecast_basis: {
                            panel_capacity_mwp: 90,
                            limit_mw: 70,
                            limit_kind: "inverter_capacity",
                            measurement_basis: "ac_generation",
                            history_from: "2025-01-01",
                            history_through: "2026-10-31",
                            meter_days: 28,
                            simulated: false,
                            configuration_assumed: null,
                        },
                    }),
                ],
            }),
        );
        expect(body).toContain("<bdi>Solar Co</bdi> (#3) · #5");
        expect(body).toContain(
            language === "en" ? "Inverter capacity" : "İnverter gücü",
        );
        expect(body).toContain(
            language === "en" ? "28 measured days" : "28 ölçümlü gün",
        );
        expect(body.match(/90(?:\s|&nbsp;)*MWp/g)).toHaveLength(1);
    }
});

test("a saved partial outage distinguishes working panels and omits unknown history", async () => {
    const date = "2026-11-11";
    const day = forecastDay(date, {
        assumed_state: {
            panels_mwp: 0.4,
            whole_plant: false,
            station_count: 2,
            stations_in_service: 1,
            since: "2026-11-01",
        },
        forecast_basis: {
            panel_capacity_mwp: 0.8,
            limit_mw: 0.6,
            limit_kind: "export_limit",
            measurement_basis: "net_export",
            history_from: "2026-11-10",
            history_through: null,
            meter_days: null,
        },
    });
    const body = await savedPage(
        plantAddress("forecast", date),
        copy({
            plants: [plant({ displayUnits: unlicensed800KwUnits })],
            days: [day],
        }),
    );
    expect(body).toContain("400 kWp of panel capacity in service");
    expect(body).toContain(
        "1 of 2 inverter stations in service since November 1, 2026",
    );
    expect(body).toContain("Panel capacity: 800 kWp");
    expect(body).toContain("Grid export limit: 600 kW");
    expect(body).toContain("History from: November 10, 2026");
    expect(body).not.toContain("measured days");
});

test("a saved whole plant names the stations once", async () => {
    const date = "2026-11-11";
    const day = forecastDay(date, {
        assumed_state: {
            whole_plant: true,
            panels_mwp: 90,
            station_count: 28,
            stations_in_service: 28,
            since: null,
        },
    });
    for (const language of ["en", "tr"]) {
        const body = await savedPage(
            plantAddress("forecast", date),
            copy({ holder: holder({ language }), days: [day] }),
        );
        expect(body).toContain(
            language === "en"
                ? "whole plant in service (28 inverter stations, 90 MWp"
                : "santralin tamamı devrede (28 inverter istasyonu, 90 MWp",
        );
        expect(body).not.toContain("28 of 28");
    }
});

test("saved forecast and production pages render fixed hourly decimals and exact scaling", async () => {
    const date = "2026-11-11";
    const small5KwUnits = {
        ...unlicensed800KwUnits,
        summary_step: 0.01,
        hourly_step: 0.01,
        summary_decimals: 2,
        hourly_decimals: 2,
    };
    for (const language of ["en", "tr"] as const) {
        const forecastBody = await savedPage(
            plantAddress("forecast", date),
            copy({
                holder: holder({ language }),
                days: [
                    forecastDay(date, {
                        total_mwh: 1.73456,
                        rows: [
                            {
                                start: "2026-11-11T09:00:00Z",
                                end: "2026-11-11T10:00:00Z",
                                mwh: 0.5,
                                affected_mwh: null,
                            },
                            {
                                start: "2026-11-11T10:00:00Z",
                                end: "2026-11-11T11:00:00Z",
                                mwh: 1.23456,
                                affected_mwh: null,
                            },
                            {
                                start: "2026-11-11T11:00:00Z",
                                end: "2026-11-11T12:00:00Z",
                                mwh: 0,
                                affected_mwh: null,
                            },
                        ],
                    }),
                ],
            }),
        );
        expect(tableRows(forecastBody)).toEqual(
            language === "en"
                ? [
                      ["09:00–10:00", "0.500"],
                      ["10:00–11:00", "1.235"],
                      ["11:00–12:00", "0.000"],
                  ]
                : [
                      ["09:00–10:00", "0,500"],
                      ["10:00–11:00", "1,235"],
                      ["11:00–12:00", "0,000"],
                  ],
        );

        const smallBody = await savedPage(
            plantAddress("production", date),
            copy({
                holder: holder({ language }),
                plants: [plant({ displayUnits: small5KwUnits })],
                days: [
                    productionDay(date, {
                        total_mwh: 0.0010049999999999998,
                        rows: [
                            {
                                start: "2026-11-11T09:00:00Z",
                                end: "2026-11-11T10:00:00Z",
                                mwh: 0.0010049999999999998,
                                quality: "valid",
                                source: "manual",
                                provisional: false,
                            },
                        ],
                    }),
                ],
            }),
        );
        expect(smallBody).toContain(
            `<strong>${language === "en" ? "1.00" : "1,00"} <span>kWh</span></strong>`,
        );
        expect(tableRows(smallBody)[0]?.[1]).toBe(
            language === "en" ? "1.00" : "1,00",
        );
    }
});

test("renders quarter-hour production days up to 104 rows in closed hour groups and localizes sources", async () => {
    const q = HOUR / 4;
    const makeQuarterRows = (
        startIso: string,
        count: number,
        source = "manual",
    ) => {
        const startMs = Date.parse(startIso);
        return Array.from({ length: count }, (_, idx) => ({
            start: emitted(startMs + idx * q),
            end: emitted(startMs + (idx + 1) * q),
            mwh: idx === 1 ? null : idx === 5 ? 0.25 : 0.25,
            quality: idx === 1 ? null : idx === 5 ? "invalid" : "valid",
            source:
                idx === 1
                    ? null
                    : idx === 0
                      ? "settlement_injection"
                      : idx === 2
                        ? "realtime_generation"
                        : idx === 3
                          ? "unknown_provider_key"
                          : source,
            provisional: idx === 1 ? null : idx === 2,
        }));
    };

    for (const [date, timezone, startIso, count] of [
        ["2026-11-09", "UTC", "2026-11-09T00:00:00Z", 96],
        ["2026-03-29", "Europe/Berlin", "2026-03-28T23:00:00Z", 92],
        ["2026-10-25", "Europe/Berlin", "2026-10-24T22:00:00Z", 100],
        ["2026-10-25", "Antarctica/Troll", "2026-10-24T22:00:00Z", 104],
    ] as const) {
        const body = await savedPage(
            plantAddress("production", date),
            copy({
                holder: holder({ language: "tr" }),
                plants: [plant({ readOn: "2026-11-12", timezone })],
                days: [
                    productionDay(date, {
                        timezone,
                        total_mwh: null,
                        complete: false,
                        rows: makeQuarterRows(startIso, count, "operator"),
                    }),
                ],
            }),
        );
        expect(shownDay(body), `${timezone} ${count}`).toBe(date);
        // Closed-by-default <details class="hour-group"> blocks outside <table> (1 per hour).
        const detailsMatches =
            body.match(/<details class="hour-group">/g) ?? [];
        expect(detailsMatches, `${timezone} ${count}`).toHaveLength(count / 4);
        expect(body).not.toContain('<details class="hour-group" open');
        // Never nest <details> inside <table>.
        for (const tableHtml of body.match(/<table>[\s\S]*?<\/table>/g) ?? []) {
            expect(tableHtml).not.toContain("<details");
        }
        // First hour (missing 2nd quarter) and second hour (invalid 2nd quarter) show "Eksik".
        expect(body).toContain("Eksik");
        // Turkish page localizes every known source key and maps unknown keys to "—"; never raw keys.
        const cells = tableRows(body);
        expect(cells).toHaveLength(count);
        expect(cells[0]?.[3]).toBe("UEVM");
        expect(cells[1]?.[3]).toBe("—");
        expect(cells[2]?.[3]).toBe("Gerçek zamanlı");
        expect(cells[3]?.[3]).toBe("—");
        expect(cells[4]?.[3]).toBe("Girilen");
        expect(body).not.toMatch(
            /<td>(?:manual|operator|realtime_generation|unknown_provider_key)<\/td>/,
        );
    }

    // English saved quarter page renders English localized sources ("Entered", "Real-time", "UEVM", "—").
    const enBody = await savedPage(
        plantAddress("production", "2026-11-09"),
        copy({
            holder: holder({ language: "en" }),
            days: [
                productionDay("2026-11-09", {
                    timezone: "UTC",
                    total_mwh: null,
                    complete: false,
                    rows: makeQuarterRows("2026-11-09T00:00:00Z", 96, "manual"),
                }),
            ],
        }),
    );
    const enCells = tableRows(enBody);
    expect(enCells[0]?.[3]).toBe("UEVM");
    expect(enCells[2]?.[3]).toBe("Real-time");
    expect(enCells[3]?.[3]).toBe("—");
    expect(enCells[4]?.[3]).toBe("Entered");
    expect(enBody).toContain("Incomplete");

    // 105 rows are rejected cleanly.
    const tooMany = await savedPage(
        plantAddress("production", "2026-11-09"),
        copy({
            days: [
                productionDay("2026-11-09", {
                    timezone: "UTC",
                    rows: Array.from({ length: 105 }, (_, idx) => ({
                        start: emitted(
                            Date.parse("2026-11-09T00:00:00Z") +
                                idx * (HOUR / 6),
                        ),
                        end: emitted(
                            Date.parse("2026-11-09T00:00:00Z") +
                                (idx + 1) * (HOUR / 6),
                        ),
                        mwh: 0.1,
                        quality: "valid",
                        source: "manual",
                        provisional: false,
                    })),
                }),
            ],
        }),
    );
    expect(shownDay(tooMany)).toBeUndefined();
    expect(tooMany).toContain(
        "No figures of this kind are saved for this plant yet.",
    );

    // Hourly production day keeps its flat <table> without <details class="hour-group">.
    const hourlyBody = await savedPage(
        plantAddress("production", "2026-11-09"),
        copy({
            holder: holder({ language: "tr" }),
            days: [
                productionDay("2026-11-09", {
                    rows: hours("2026-11-09", 3).map((interval, idx) => ({
                        ...interval,
                        mwh: 1,
                        quality: "valid",
                        source: [
                            "settlement_injection",
                            "realtime_generation",
                            "manual",
                        ][idx],
                        provisional: idx === 1,
                    })),
                }),
            ],
        }),
    );
    expect(hourlyBody).not.toContain('class="hour-group"');
    expect(tableRows(hourlyBody).map((r) => r[3])).toEqual([
        "UEVM",
        "Gerçek zamanlı",
        "Girilen",
    ]);
});

test("renders quarter-hour forecast days with overlaid bars, swatch legend, closed hours, and day-start anchoring", async () => {
    const q = HOUR / 4;
    const makeForecastQuarters = (
        startIso: string,
        count: number,
        {
            outage = false,
            skipFirst = false,
        }: { outage?: boolean; skipFirst?: boolean } = {},
    ) => {
        const startMs = Date.parse(startIso);
        const rows = [];
        for (let idx = 0; idx < count; idx += 1) {
            if (skipFirst && idx === 0) continue;
            const hour = Math.floor(idx / 4);
            const lit = hour === 9 || hour === 10;
            const mwh = lit ? 0.25 + (idx % 4) * 0.1 : 0;
            rows.push({
                start: emitted(startMs + idx * q),
                end: emitted(startMs + (idx + 1) * q),
                mwh,
                affected_mwh: outage ? (lit ? mwh * 0.5 : 0) : null,
            });
        }
        return rows;
    };

    for (const [
        language,
        heading,
        baseLabel,
        affectedLabel,
        baseColumn,
        affectedColumn,
    ] of [
        [
            "en",
            "Interval values",
            "Forecast",
            "If the outage ends",
            "Forecast (MWh)",
            "If the outage ends (MWh)",
        ],
        [
            "tr",
            "Aralık değerleri",
            "Tahmin",
            "Kesinti biterse",
            "Tahmin (MWh)",
            "Kesinti biterse (MWh)",
        ],
    ] as const) {
        const body = await savedPage(
            plantAddress("forecast", "2026-11-11"),
            copy({
                holder: holder({ language }),
                days: [
                    forecastDay("2026-11-11", {
                        timezone: "UTC",
                        daylight_windows: [
                            {
                                starts_at: "2026-11-11T09:00:00Z",
                                ends_at: "2026-11-11T11:00:00Z",
                            },
                        ],
                        total_mwh: 1.6,
                        affected: {
                            status: "outage_over",
                            total_mwh: 3.2,
                            partial: false,
                        },
                        rows: makeForecastQuarters("2026-11-11T00:00:00Z", 96, {
                            outage: true,
                        }),
                    }),
                ],
            }),
        );
        expect(shownDay(body)).toBe("2026-11-11");
        expect(body).toContain(`<summary>${heading}</summary>`);
        // Swatch-and-name legend with existing labels; never "Left bar / Right bar".
        expect(body).toContain('class="chart-legend"');
        expect(body).toContain(baseLabel);
        expect(body).toContain(affectedLabel);
        expect(body).not.toContain("Left bar:");
        expect(body).not.toContain("Soldaki çubuk:");
        // Each hour summary names both values in legend order as text (readable without colour).
        const summaries =
            body.match(
                /<details class="hour-group"[^>]*>\s*<summary>[\s\S]*?<\/summary>/g,
            ) ?? [];
        expect(summaries).toHaveLength(24);
        for (const summary of summaries) {
            const firstIdx = summary.indexOf(`${baseLabel}:`);
            const secondIdx = summary.indexOf(`${affectedLabel}:`);
            expect(firstIdx).toBeGreaterThan(-1);
            expect(secondIdx).toBeGreaterThan(firstIdx);
        }
        // Caption and three-column header appear once for the day, never repeated inside each hour.
        expect(body).not.toContain(`<caption>${heading}</caption>`);
        expect(body.split(baseColumn).length - 1).toBe(1);
        expect(body.split(affectedColumn).length - 1).toBe(1);
        // Offline SVG outage bars overlap at identical x/width pairs with zero gap between quarters.
        const focusedChart = body.split('<div class="focused-chart">').at(-1)!;
        const rectBounds = (cls: string) =>
            [
                ...focusedChart.matchAll(
                    new RegExp(
                        `<rect class="${cls}" x="([0-9.]+)" y="[0-9.]+" width="([0-9.]+)"`,
                        "g",
                    ),
                ),
            ].map(([, x, width]) => ({ x: Number(x), width: Number(width) }));
        const normalBars = rectBounds("energy");
        const affectedBars = rectBounds("affected");
        expect(normalBars).toHaveLength(8);
        expect(affectedBars).toEqual(normalBars);
        for (let idx = 0; idx < normalBars.length - 1; idx += 1) {
            const current = normalBars[idx]!;
            const next = normalBars[idx + 1]!;
            expect(Math.abs(current.x + current.width - next.x)).toBeLessThan(
                0.05,
            );
        }
        expect(body.match(/<details class="hour-group">/g)).toHaveLength(24);
        // Never nest <details> inside <table>.
        for (const tableHtml of body.match(/<table[\s\S]*?<\/table>/g) ?? []) {
            expect(tableHtml).not.toContain("<details");
        }
    }

    // Write forecast days through the real saved-store boundary at 100, 104 and 105 rows,
    // verify persisted records, and render the persisted 100- and 104-row days offline.
    const writeWithRealStore = async (
        db: SavedDatabase,
        attemptedAt: number,
        answerPayload: StoreDaysAnswer,
    ) => {
        const prevDb = globalThis.indexedDB;
        const prevRange = globalThis.IDBKeyRange;
        const prevMatchMedia = globalThis.matchMedia;
        Object.assign(globalThis, {
            indexedDB: db.indexedDB,
            IDBKeyRange: db.IDBKeyRange,
            matchMedia: (query: string) => ({
                matches: query === "(display-mode: standalone)",
            }),
        });
        try {
            return await writeDays(
                { user: 7, session: "tag-1" },
                KEY,
                attemptedAt,
                answerPayload,
                deadline(5_000),
            );
        } finally {
            Object.assign(globalThis, {
                indexedDB: prevDb,
                IDBKeyRange: prevRange,
                matchMedia: prevMatchMedia,
            });
        }
    };

    const attemptedAt = NOW - HOUR;
    const storeDb = copy({
        plants: [plant({ attemptedAt, refreshedAt: null })],
        days: [],
    });
    const overLimitRows = Array.from({ length: 105 }, (_, idx) => ({
        start: emitted(Date.parse("2026-10-24T00:00:00Z") + idx * (HOUR / 6)),
        end: emitted(
            Date.parse("2026-10-24T00:00:00Z") + (idx + 1) * (HOUR / 6),
        ),
        mwh: 0.1,
        affected_mwh: null,
    }));
    const writtenBerlinAndTooMany = await writeWithRealStore(
        storeDb,
        attemptedAt,
        {
            name: "North field",
            today: "2026-10-26",
            timezone: "Europe/Berlin",
            display_units: defaultDisplayUnits,
            forecast: [
                forecastDay("2026-10-25", {
                    timezone: "Europe/Berlin",
                    rows: makeForecastQuarters("2026-10-24T22:00:00Z", 100),
                }),
                forecastDay("2026-10-24", {
                    timezone: "UTC",
                    rows: overLimitRows,
                }),
            ],
            production: [],
        },
    );
    expect(writtenBerlinAndTooMany).toBe(true);
    expect(storeDb.days()).toHaveLength(1);
    const berlinBody = await savedPage(
        plantAddress("forecast", "2026-10-25"),
        storeDb,
    );
    expect(shownDay(berlinBody)).toBe("2026-10-25");
    expect(tableRows(berlinBody)).toHaveLength(100);
    const rejected105Body = await savedPage(
        plantAddress("forecast", "2026-10-24"),
        storeDb,
    );
    expect(shownDay(rejected105Body)).toBeUndefined();

    const trollDb = copy({
        plants: [plant({ attemptedAt, refreshedAt: null })],
        days: [],
    });
    const writtenTroll = await writeWithRealStore(trollDb, attemptedAt, {
        name: "North field",
        today: "2026-10-26",
        timezone: "Antarctica/Troll",
        display_units: defaultDisplayUnits,
        forecast: [
            forecastDay("2026-10-25", {
                timezone: "Antarctica/Troll",
                rows: makeForecastQuarters("2026-10-24T22:00:00Z", 104),
            }),
            forecastDay("2026-10-24", {
                timezone: "UTC",
                rows: overLimitRows,
            }),
        ],
        production: [],
    });
    expect(writtenTroll).toBe(true);
    expect(trollDb.days()).toHaveLength(1);
    const trollBody = await savedPage(
        plantAddress("forecast", "2026-10-25"),
        trollDb,
    );
    expect(shownDay(trollBody)).toBe("2026-10-25");
    expect(tableRows(trollBody)).toHaveLength(104);

    // Service worker also rejects an already-stored 105-row forecast day directly.
    const tooManyForecast = await savedPage(
        plantAddress("forecast", "2026-11-11"),
        copy({
            days: [
                forecastDay("2026-11-11", {
                    timezone: "UTC",
                    rows: overLimitRows,
                }),
            ],
        }),
    );
    expect(shownDay(tooManyForecast)).toBeUndefined();

    // Missing first quarter of a forecast day (skipFirst: true) keeps midnight anchored at 00:00-01:00 and incomplete.
    const missingFirstForecastDb = copy({
        plants: [plant({ attemptedAt, refreshedAt: null })],
        days: [],
    });
    expect(
        await writeWithRealStore(missingFirstForecastDb, attemptedAt, {
            name: "North field",
            today: "2026-11-11",
            timezone: "UTC",
            display_units: defaultDisplayUnits,
            forecast: [
                forecastDay("2026-11-11", {
                    timezone: "UTC",
                    rows: makeForecastQuarters("2026-11-11T00:00:00Z", 96, {
                        skipFirst: true,
                    }),
                }),
            ],
            production: [],
        }),
    ).toBe(true);
    const missingFirstForecast = await savedPage(
        plantAddress("forecast", "2026-11-11"),
        missingFirstForecastDb,
    );
    expect(missingFirstForecast).toContain(
        '<span class="hour-label">00:00–01:00</span><span class="hour-total">—</span> <span class="hour-flag">Incomplete</span>',
    );
    expect(missingFirstForecast).not.toContain("00:15–01:15");
    expect(tableRows(missingFirstForecast)).toHaveLength(95);

    // Missing first quarter of a production day still anchors hour groups on local day start (00:00-01:00).
    const missingFirstProd = await savedPage(
        plantAddress("production", "2026-11-09"),
        copy({
            days: [
                productionDay("2026-11-09", {
                    timezone: "UTC",
                    total_mwh: null,
                    complete: false,
                    rows: [
                        {
                            start: "2026-11-09T00:15:00Z",
                            end: "2026-11-09T00:30:00Z",
                            mwh: 0.25,
                            quality: "valid",
                            source: "manual",
                            provisional: false,
                        },
                        {
                            start: "2026-11-09T00:30:00Z",
                            end: "2026-11-09T00:45:00Z",
                            mwh: 0.25,
                            quality: "valid",
                            source: "manual",
                            provisional: false,
                        },
                        {
                            start: "2026-11-09T00:45:00Z",
                            end: "2026-11-09T01:00:00Z",
                            mwh: 0.25,
                            quality: "valid",
                            source: "manual",
                            provisional: false,
                        },
                        {
                            start: "2026-11-09T01:00:00Z",
                            end: "2026-11-09T01:15:00Z",
                            mwh: 0.25,
                            quality: "valid",
                            source: "manual",
                            provisional: false,
                        },
                    ],
                }),
            ],
        }),
    );
    expect(missingFirstProd).toContain(
        '<span class="hour-label">00:00–01:00</span>',
    );
    expect(missingFirstProd).not.toContain("00:15–01:15");
});

test("the service worker never serves saved plants or cached notices for /app/proof or /app/proof/", async () => {
    const worker = savedWorker(copy());
    for (const pathname of ["/app/proof", "/app/proof/"]) {
        const nav = await worker.navigate({
            url: `${ORIGIN}${pathname}`,
            mode: "navigate",
        });
        expect(nav.answer, `navigate ${pathname}`).toBeUndefined();
        for (const display of ["tab", "installed"] as const) {
            const savedReq = await worker.navigate({
                url: `${ORIGIN}${pathname}`,
                mode: "same-origin",
                display,
            });
            expect(
                savedReq.answer,
                `display=${display} ${pathname}`,
            ).toBeUndefined();
        }
    }
});

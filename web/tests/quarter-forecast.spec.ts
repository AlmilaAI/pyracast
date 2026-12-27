import { expect, test, type Page } from "./support/test";
import {
    answer,
    firstAccount,
    mockApi,
    paged,
    plant,
    region,
    sessionIdentity,
} from "./support/workspace";
import { downloadedRecords } from "./support/workbook";

const QUARTER_MS = 15 * 60_000;
const HOUR_MS = 3_600_000;

function makeQuarterRows(
    dayStartIso: string,
    hourCount: number,
    powerAt: (hour: number, quarter: number) => number | null,
    { skipFirst = false }: { skipFirst?: boolean } = {},
) {
    const startMs = Date.parse(dayStartIso);
    const rows = [];
    for (let h = 0; h < hourCount; h += 1) {
        for (let q = 0; q < 4; q += 1) {
            if (skipFirst && h === 0 && q === 0) continue;
            const s = startMs + h * HOUR_MS + q * QUARTER_MS;
            const e = s + QUARTER_MS;
            const power = powerAt(h, q);
            rows.push({
                start: new Date(s).toISOString(),
                end: new Date(e).toISOString(),
                mean_power_mw: power,
                energy_mwh: power == null ? null : power * 0.25,
                quality_flags: [],
            });
        }
    }
    return rows;
}

async function openQuarterForecast(
    page: Page,
    {
        date = "2026-11-14",
        timezone = "Europe/Istanbul",
        dayStartIso = "2026-11-13T21:00:00.000Z",
        hourCount = 24,
        language = "en",
        resolution = 15,
        outage = false,
        retrospective = false,
        skipFirst = false,
        allDay = false,
        daylightOverride,
    }: {
        date?: string;
        timezone?: string;
        dayStartIso?: string;
        hourCount?: number;
        language?: "en" | "tr";
        resolution?: 15 | 60;
        outage?: boolean;
        retrospective?: boolean;
        skipFirst?: boolean;
        allDay?: boolean;
        daylightOverride?: { start: string; end: string }[];
    } = {},
) {
    await page.clock.setFixedTime(new Date("2026-11-14T08:00:00Z"));
    await mockApi(page);
    await page.route("**/api/session/", (route) =>
        route.fulfill({
            json: { ...sessionIdentity(firstAccount), language },
        }),
    );
    await page.route("**/api/tenants/1/sites/", (route) =>
        route.fulfill({
            json: paged([
                {
                    ...region,
                    timezone,
                    plant: { ...plant, forecast_interval_minutes: 15 },
                    reminder: null,
                },
            ]),
        }),
    );

    const dayEndIso = new Date(
        Date.parse(dayStartIso) + hourCount * HOUR_MS,
    ).toISOString();
    const powerAt = (h: number, q: number) =>
        allDay || h === 9 || h === 10 ? 1 + q * 0.5 : 0;
    const intervals =
        resolution === 15
            ? makeQuarterRows(dayStartIso, hourCount, powerAt, { skipFirst })
            : Array.from({ length: hourCount }, (_, h) => {
                  const s = Date.parse(dayStartIso) + h * HOUR_MS;
                  const p = h === 9 || h === 10 ? 1.75 : 0;
                  return {
                      start: new Date(s).toISOString(),
                      end: new Date(s + HOUR_MS).toISOString(),
                      mean_power_mw: p,
                      energy_mwh: p,
                      quality_flags: [],
                  };
              });

    const affectedIntervals = intervals.map((row) => ({
        ...row,
        mean_power_mw:
            typeof row.mean_power_mw === "number" && row.mean_power_mw > 0
                ? row.mean_power_mw * 0.5
                : 0,
        energy_mwh:
            typeof row.energy_mwh === "number" && row.energy_mwh > 0
                ? row.energy_mwh * 0.5
                : 0,
    }));

    const figure = {
        start: dayStartIso,
        end: dayEndIso,
        complete: true,
        resolution_minutes: resolution,
        energy_mwh: 3.5,
        coverage_fraction: 1,
        quality_flags: [],
        daylight: {
            status: "normal" as const,
            complete: true,
            energy_mwh: 3.5,
            coverage_fraction: 1,
            windows: daylightOverride ?? [
                {
                    start: new Date(
                        Date.parse(dayStartIso) + 6 * HOUR_MS,
                    ).toISOString(),
                    end: new Date(
                        Date.parse(dayStartIso) + 17 * HOUR_MS,
                    ).toISOString(),
                },
            ],
        },
        intervals,
    };

    const requests: URLSearchParams[] = [];
    await page.route("**/plants/21/forecast/**", (route) => {
        requests.push(new URL(route.request().url()).searchParams);
        return route.fulfill({
            json: answer("PlantForecastOutput", {
                date,
                timezone,
                freshness: retrospective ? "missing" : "fresh",
                configuration_id: 31,
                result: retrospective ? null : figure,
                retrospective: retrospective ? figure : null,
                outage_scenario:
                    outage && !retrospective
                        ? {
                              evaluated_at: "2026-11-14T06:00:00Z",
                              status: "estimated",
                              incident_revision_ids: [1],
                              incidents: [],
                              result: {
                                  ...figure,
                                  energy_mwh: 1.75,
                                  daylight: {
                                      ...figure.daylight,
                                      energy_mwh: 1.75,
                                  },
                                  intervals: affectedIntervals,
                              },
                          }
                        : null,
                other_figure:
                    outage && !retrospective
                        ? { assumption: "outage_over", result: figure }
                        : null,
            }),
        });
    });

    await page.goto(`/app/w/1/plants/11/forecast/?date=${date}`);
    return requests;
}

test("15-minute forecast renders gapless quarter chart, closed hour table with disclosure, and quarter file at 390 px", async ({
    page,
}) => {
    await page.setViewportSize({ width: 390, height: 844 });
    const requests = await openQuarterForecast(page, {
        outage: true,
        // Intentionally wider Astral daylight window (06:00-17:00) than producing hours (09:00-11:00)
        // to prove online quarter view uses dataIntervalRange positive power, not daylight.windows.
        daylightOverride: [
            {
                start: "2026-11-14T03:00:00.000Z",
                end: "2026-11-14T14:00:00.000Z",
            },
        ],
    });

    await expect(page.locator(".chart.quarter")).toBeVisible();
    await expect(page.locator(".chart-legend")).toHaveText(
        "ForecastIf the outage ends",
    );
    // Default view shows only the 2 producing hours (09:00-11:00 = 8 quarters), not 06:00-17:00 daylight.
    await expect(page.locator(".chart.quarter .chart-column")).toHaveCount(8);

    // The bars hold the energy of the table, in its unit.
    const energies = await page
        .locator(".chart.quarter .chart-column")
        .evaluateAll((columns) =>
            columns.map((column) =>
                Number(
                    /if the outage ends: ([\d.]+)\sMWh/i.exec(
                        (column as HTMLElement).title,
                    )?.[1],
                ),
            ),
        );
    const hours = await page
        .locator("tr.forecast-hour-row td:last-child .interval-value")
        .allTextContents();
    const total = (values: number[]) => values.reduce((a, b) => a + b, 0);
    expect(total(energies)).toBeCloseTo(total(hours.map(Number)), 3);

    // Bars of the two outage series overlap at full column width, with zero chart gap and zero radius.
    const barGeometry = await page.locator(".chart.quarter").evaluate((el) => {
        const chartStyle = getComputedStyle(el);
        const col = el.querySelector<HTMLElement>(".chart-column")!;
        const bars = Array.from(col.children) as HTMLElement[];
        const colRect = col.getBoundingClientRect();
        const rects = bars.map((bar) => ({
            left: bar.getBoundingClientRect().left,
            width: bar.getBoundingClientRect().width,
            radius: getComputedStyle(bar).borderTopLeftRadius,
        }));
        return {
            gap: chartStyle.columnGap || chartStyle.gap,
            colLeft: colRect.left,
            colWidth: colRect.width,
            rects,
        };
    });
    expect(barGeometry.gap).toBe("0px");
    expect(barGeometry.rects).toHaveLength(2);
    for (const bar of barGeometry.rects) {
        expect(Math.abs(bar.left - barGeometry.colLeft)).toBeLessThan(0.5);
        expect(Math.abs(bar.width - barGeometry.colWidth)).toBeLessThan(0.5);
        expect(bar.radius).toBe("0px");
    }

    const section = page.locator(".interval-section");
    await expect(section.locator("h3")).toHaveText("Hourly values");
    await expect(section.locator("tr.forecast-hour-row")).toHaveCount(2);
    await expect(section.locator("tr.forecast-quarter-row")).toHaveCount(0);
    // Never nest <details> inside <table>.
    await expect(section.locator("table details")).toHaveCount(0);

    // Table has no sideways scroll of its own at 390 px.
    const tableOverflow = await section.evaluate((el) => {
        const scroll = el.querySelector<HTMLElement>(".table-scroll")!;
        const tbl = el.querySelector<HTMLElement>("table")!;
        return {
            scroll: scroll.scrollWidth > scroll.clientWidth,
            table: tbl.scrollWidth > scroll.clientWidth,
            role: scroll.getAttribute("role"),
        };
    });
    expect(tableOverflow).toEqual({ scroll: false, table: false, role: null });

    // Hour row total sums unrounded floats (outage first: 0.875 MWh; without outage: 1.750 MWh).
    // Open button carries aria-controls referencing its 4 mounted quarter rows.
    const firstHour = section.locator("tr.forecast-hour-row").first();
    const firstToggle = firstHour.locator("button[aria-expanded]");
    await expect(firstToggle).toHaveAttribute("aria-expanded", "false");
    expect(await firstToggle.getAttribute("aria-controls")).toBeNull();
    await firstToggle.click();
    await expect(firstToggle).toHaveAttribute("aria-expanded", "true");
    await expect(section.locator("tr.forecast-quarter-row")).toHaveCount(4);
    const openControls = await firstToggle.getAttribute("aria-controls");
    expect(openControls?.split(" ")).toHaveLength(4);
    for (const rowId of openControls!.split(" ")) {
        await expect(section.locator(`[id="${rowId}"]`)).toHaveCount(1);
    }
    await expect(firstHour.locator(".interval-value")).toHaveText([
        "0.875",
        "1.750",
    ]);

    await firstToggle.click();
    await expect(section.locator("tr.forecast-quarter-row")).toHaveCount(0);
    await firstToggle.click();
    await expect(section.locator("tr.forecast-quarter-row")).toHaveCount(4);

    // No "Show full day" checkbox on the Forecast tab.
    await expect(page.getByLabel("Show full day")).toHaveCount(0);

    const overflow = await page.evaluate(
        () =>
            document.documentElement.scrollWidth >
            document.documentElement.clientWidth,
    );
    expect(overflow).toBe(false);

    // The file holds one row per daylight quarter (06:00-17:00) in plant time and no subtotal rows.
    const download = page.waitForEvent("download");
    await page
        .getByRole("button", { name: "Download Excel", exact: true })
        .click();
    const parsed = await downloadedRecords(await download);
    expect(parsed).toHaveLength(44);
    expect(parsed[0]).toMatchObject({
        Date: "2026-11-14",
        Start: "06:00",
        End: "06:15",
    });
    expect(parsed.at(-1)).toMatchObject({
        Date: "2026-11-14",
        Start: "16:45",
        End: "17:00",
    });

    // Another day starts with every hour closed again.
    await page.getByLabel("Day", { exact: true }).fill("2026-11-15");
    await expect(section.locator("tr.forecast-hour-row")).toHaveCount(2);
    await expect(section.locator("tr.forecast-quarter-row")).toHaveCount(0);

    // Browser omitted resolution_minutes on /forecast/.
    expect(requests.every((q) => q.get("resolution_minutes") === null)).toBe(
        true,
    );
});

test("retrospective quarter forecast renders 1px outlined bars and fallback 60-minute day stays hourly", async ({
    page,
}) => {
    await page.setViewportSize({ width: 390, height: 844 });
    await openQuarterForecast(page, {
        retrospective: true,
        language: "tr",
    });
    await expect(page.locator(".chart.outlined.quarter")).toBeVisible();
    await expect(page.locator(".interval-section > h3")).toHaveText(
        "Saatlik değerler",
    );
    await expect(page.locator(".chart-title")).toHaveText(
        "15 dakikalık üretim (MWh)",
    );
    const borderWidth = await page
        .locator(".chart.outlined.quarter .chart-column > .positive")
        .first()
        .evaluate((el) => getComputedStyle(el).borderLeftWidth);
    expect(borderWidth).toBe("1px");
    const download = page.waitForEvent("download");
    await page
        .getByRole("button", { name: "Excel indir", exact: true })
        .click();
    expect(await downloadedRecords(await download)).toHaveLength(44);

    // Fallback day whose issue holds only "60" stays hourly with no notice.
    await openQuarterForecast(page, { resolution: 60, language: "en" });
    await expect(page.locator(".chart.quarter")).toHaveCount(0);
    await expect(page.locator(".interval-section > h3")).toHaveText(
        "Hourly values",
    );
    await expect(page.locator("tr.forecast-hour-row")).toHaveCount(0);
});

test("quarter forecast handles Europe/Berlin DST 92/100 quarters and missing first quarter anchored on day start", async ({
    page,
}) => {
    // Spring 2026-03-29 (23h, 92 quarters) with first quarter 00:00-00:15 missing.
    await openQuarterForecast(page, {
        date: "2026-03-29",
        timezone: "Europe/Berlin",
        dayStartIso: "2026-03-28T23:00:00.000Z",
        hourCount: 23,
        skipFirst: true,
        allDay: true,
    });
    await expect(page.locator(".chart.quarter .chart-column")).toHaveCount(92);
    await expect(page.locator("tr.forecast-hour-row")).toHaveCount(23);
    const firstHour = page.locator("tr.forecast-hour-row").first();
    await expect(firstHour).toContainText("00:00 (UTC+1)–01:00 (UTC+1)");
    await expect(firstHour.locator(".interval-value")).toHaveText("—");

    // Autumn 2026-10-25 (25h, 100 quarters) labels repeated 02:00 hours with UTC+2 and UTC+1.
    await openQuarterForecast(page, {
        date: "2026-10-25",
        timezone: "Europe/Berlin",
        dayStartIso: "2026-10-24T22:00:00.000Z",
        hourCount: 25,
        allDay: true,
    });
    await expect(page.locator(".chart.quarter .chart-column")).toHaveCount(100);
    await expect(page.locator("tr.forecast-hour-row")).toHaveCount(25);
    const tableText = await page
        .locator("table.forecast-interval-table")
        .innerText();
    expect(tableText).toContain("02:00 (UTC+2)–02:00 (UTC+1)");
    expect(tableText).toContain("02:00 (UTC+1)–03:00 (UTC+1)");
});

test("a zero hour between producing hours stays in the table and shows its quarters", async ({
    page,
}) => {
    await page.clock.setFixedTime(new Date("2026-11-14T08:00:00Z"));
    await mockApi(page);
    await page.route("**/api/tenants/1/sites/", (route) =>
        route.fulfill({
            json: paged([
                {
                    ...region,
                    timezone: "Europe/Istanbul",
                    plant: { ...plant, forecast_interval_minutes: 15 },
                    reminder: null,
                },
            ]),
        }),
    );
    const dayStartIso = "2026-11-13T21:00:00.000Z";
    const dayEndIso = "2026-11-14T21:00:00.000Z";
    // Hours 9 and 11 produce; hour 10 is zero and stays in range.
    const intervals = makeQuarterRows(dayStartIso, 24, (h, q) =>
        h === 9 || h === 11 ? 1 + q * 0.5 : 0,
    );
    await page.route("**/plants/21/forecast/**", (route) =>
        route.fulfill({
            json: answer("PlantForecastOutput", {
                date: "2026-11-14",
                timezone: "Europe/Istanbul",
                freshness: "fresh",
                issue: {
                    slot_at: "2026-11-14T05:00:00Z",
                    issued_at: "2026-11-14T05:00:00Z",
                },
                result: {
                    start: dayStartIso,
                    end: dayEndIso,
                    complete: true,
                    resolution_minutes: 15,
                    energy_mwh: 3.5,
                    coverage_fraction: 1,
                    quality_flags: [],
                    daylight: {
                        status: "normal",
                        complete: true,
                        energy_mwh: 3.5,
                        coverage_fraction: 1,
                        windows: [
                            {
                                start: "2026-11-14T03:00:00.000Z",
                                end: "2026-11-14T14:00:00.000Z",
                            },
                        ],
                    },
                    intervals,
                },
                retrospective: null,
                outage_scenario: null,
            }),
        }),
    );
    await page.goto("/app/");
    await page
        .getByRole("link", { name: /East array|Antalya solar park/ })
        .click();

    await expect(page.getByLabel("Show full day")).toHaveCount(0);
    const section = page.locator(".interval-section");
    await expect(section.locator("tr.forecast-hour-row")).toHaveCount(3);
    await expect(section.locator("tr.forecast-quarter-row")).toHaveCount(0);

    const closedToggle = section
        .locator("tr.forecast-hour-row")
        .nth(1)
        .locator("button[aria-expanded]");
    await expect(closedToggle).toHaveAttribute("aria-expanded", "false");
    expect(await closedToggle.getAttribute("aria-controls")).toBeNull();

    await closedToggle.click();
    await expect(closedToggle).toHaveAttribute("aria-expanded", "true");
    const controlled = (await closedToggle.getAttribute("aria-controls"))
        ?.split(" ")
        .filter(Boolean);
    expect(controlled).toHaveLength(4);
    await expect(section.locator("tr.forecast-quarter-row")).toHaveCount(4);
    for (const rowId of controlled!) {
        const quarterRow = section.locator(`[id="${rowId}"]`);
        await expect(quarterRow).toHaveCount(1);
        await expect(quarterRow.locator(".interval-value")).toHaveText("0.000");
    }
});

test("quarter forecast with mixed full-stop and unknown-impact outages preserves zeroed stop quarters and omits incomplete total", async ({
    page,
}) => {
    await page.clock.setFixedTime(new Date("2026-11-14T08:00:00Z"));
    await mockApi(page);
    await page.route("**/api/tenants/1/sites/", (route) =>
        route.fulfill({
            json: paged([
                {
                    ...region,
                    timezone: "Europe/Istanbul",
                    plant: { ...plant, forecast_interval_minutes: 15 },
                    reminder: null,
                },
            ]),
        }),
    );
    const dayStartIso = "2026-11-13T21:00:00.000Z";
    const dayEndIso = "2026-11-14T21:00:00.000Z";
    const normalIntervals = makeQuarterRows(dayStartIso, 24, (h) =>
        h === 9 || h === 10 || h === 11 ? 4 : 0,
    );
    // Hour 9: unaffected (1.0 MWh/q = 4.0 MWh), Hour 10: known full stop (0), Hour 11: unknown impact (null).
    const affectedIntervals = makeQuarterRows(dayStartIso, 24, (h) =>
        h === 9 ? 4 : h === 10 ? 0 : h === 11 ? null : 0,
    );
    await page.route("**/plants/21/forecast/**", (route) =>
        route.fulfill({
            json: answer("PlantForecastOutput", {
                date: "2026-11-14",
                timezone: "Europe/Istanbul",
                freshness: "fresh",
                issue: {
                    slot_at: "2026-11-14T05:00:00Z",
                    issued_at: "2026-11-14T05:00:00Z",
                },
                result: {
                    start: dayStartIso,
                    end: dayEndIso,
                    complete: true,
                    resolution_minutes: 15,
                    energy_mwh: 12,
                    coverage_fraction: 1,
                    quality_flags: [],
                    daylight: {
                        status: "normal",
                        complete: true,
                        energy_mwh: 12,
                        coverage_fraction: 1,
                        windows: [
                            {
                                start: "2026-11-14T03:00:00.000Z",
                                end: "2026-11-14T14:00:00.000Z",
                            },
                        ],
                    },
                    intervals: normalIntervals,
                },
                retrospective: null,
                outage_scenario: {
                    status: "unknown_impact",
                    incidents: [
                        { id: 31, effect: "plant_stopped" },
                        { id: 32, effect: "unknown" },
                    ],
                    result: {
                        start: dayStartIso,
                        end: dayEndIso,
                        complete: false,
                        resolution_minutes: 15,
                        energy_mwh: null,
                        coverage_fraction: 0.9,
                        quality_flags: [],
                        daylight: {
                            status: "normal",
                            complete: false,
                            energy_mwh: null,
                            coverage_fraction: 0.9,
                            windows: [
                                {
                                    start: "2026-11-14T03:00:00.000Z",
                                    end: "2026-11-14T14:00:00.000Z",
                                },
                            ],
                        },
                        intervals: affectedIntervals,
                    },
                },
            }),
        }),
    );
    await page.goto("/app/");
    await page
        .getByRole("link", { name: /East array|Antalya solar park/ })
        .click();

    await expect(page.locator(".day-total")).toHaveCount(0);
    await expect(page.locator(".chart-legend")).toHaveCount(0);
    const section = page.locator(".interval-section");
    await expect(section.getByRole("columnheader")).toHaveText([
        "Time",
        "Forecast (MWh)",
    ]);
    await expect(
        section.locator("tr.forecast-hour-row .interval-value"),
    ).toHaveText(["4.000", "0.000", "—"]);
    for (const toggle of await section.locator("button[aria-expanded]").all())
        await toggle.click();
    await expect(
        section.locator("tr.forecast-quarter-row .interval-value"),
    ).toHaveText([
        "1.000",
        "1.000",
        "1.000",
        "1.000",
        "0.000",
        "0.000",
        "0.000",
        "0.000",
        "—",
        "—",
        "—",
        "—",
    ]);
});

test("quarter forecast handles all-zero days without explicit bounds and estimated outage scenarios with missing affected quarters", async ({
    page,
}) => {
    await page.clock.setFixedTime(new Date("2026-11-14T08:00:00Z"));
    await mockApi(page);
    await page.route("**/api/tenants/1/sites/", (route) =>
        route.fulfill({
            json: paged([
                {
                    ...region,
                    timezone: "Europe/Istanbul",
                    plant: { ...plant, forecast_interval_minutes: 15 },
                    reminder: null,
                },
            ]),
        }),
    );
    const dayStartIso = "2026-11-13T21:00:00.000Z";
    const zeroIntervals = makeQuarterRows(dayStartIso, 24, () => 0);
    const nextDayStartIso = "2026-11-14T21:00:00.000Z";
    const normalIntervals = makeQuarterRows(nextDayStartIso, 24, (h) =>
        h === 9 ? 2 : 0,
    );
    const partialAffected = makeQuarterRows(nextDayStartIso, 24, (h, q) =>
        h === 9 ? (q === 0 ? null : 1) : 0,
    );

    await page.route("**/plants/21/forecast/**", (route) => {
        const url = new URL(route.request().url());
        const requestedDate = url.searchParams.get("date") ?? "2026-11-14";
        if (requestedDate === "2026-11-15") {
            return route.fulfill({
                json: answer("PlantForecastOutput", {
                    date: "2026-11-15",
                    timezone: "Europe/Istanbul",
                    freshness: "fresh",
                    issue: {
                        slot_at: "2026-11-14T05:00:00Z",
                        issued_at: "2026-11-14T05:00:00Z",
                    },
                    result: {
                        start: nextDayStartIso,
                        end: "2026-11-15T21:00:00.000Z",
                        complete: true,
                        resolution_minutes: 15,
                        energy_mwh: 2,
                        coverage_fraction: 1,
                        quality_flags: [],
                        daylight: {
                            status: "normal",
                            complete: true,
                            energy_mwh: 2,
                            coverage_fraction: 1,
                            windows: [],
                        },
                        intervals: normalIntervals,
                    },
                    retrospective: null,
                    outage_scenario: {
                        evaluated_at: "2026-11-14T06:00:00Z",
                        status: "estimated",
                        incident_revision_ids: [1],
                        incidents: [],
                        result: {
                            start: nextDayStartIso,
                            end: "2026-11-15T21:00:00.000Z",
                            complete: false,
                            resolution_minutes: 15,
                            energy_mwh: null,
                            coverage_fraction: 0.9,
                            quality_flags: [],
                            daylight: {
                                status: "normal",
                                complete: false,
                                energy_mwh: null,
                                coverage_fraction: 0.9,
                                windows: [],
                            },
                            intervals: partialAffected,
                        },
                    },
                    other_figure: {
                        assumption: "outage_over",
                        result: {
                            start: nextDayStartIso,
                            end: "2026-11-15T21:00:00.000Z",
                            complete: true,
                            resolution_minutes: 15,
                            energy_mwh: 2,
                            coverage_fraction: 1,
                            quality_flags: [],
                            intervals: normalIntervals,
                        },
                    },
                }),
            });
        }
        return route.fulfill({
            json: answer("PlantForecastOutput", {
                date: "2026-11-14",
                timezone: "Europe/Istanbul",
                freshness: "fresh",
                issue: {
                    slot_at: "2026-11-14T05:00:00Z",
                    issued_at: "2026-11-14T05:00:00Z",
                },
                result: {
                    complete: true,
                    resolution_minutes: 15,
                    energy_mwh: 0,
                    coverage_fraction: 1,
                    quality_flags: [],
                    daylight: {
                        status: "normal",
                        complete: true,
                        energy_mwh: 0,
                        coverage_fraction: 1,
                        windows: [],
                    },
                    intervals: zeroIntervals,
                },
                retrospective: null,
                outage_scenario: null,
            }),
        });
    });

    await page.goto("/app/w/1/plants/11/forecast/?date=2026-11-14");
    const section = page.locator(".interval-section");
    await expect(section.locator("tr.forecast-hour-row")).toHaveCount(24);
    await expect(
        section
            .locator("tr.forecast-hour-row")
            .first()
            .locator(".interval-value"),
    ).toHaveText("0.000");

    // Switch to estimated scenario with a missing affected quarter: shows missing note and "—" in the affected hour total.
    await page.getByLabel("Day", { exact: true }).fill("2026-11-15");
    await expect(section.locator("tr.forecast-hour-row")).toHaveCount(1);
    await expect(
        section.locator("tr.forecast-hour-row .interval-value"),
    ).toHaveText(["—", "2.000"]);
    await expect(page.locator(".day-total")).toHaveCount(1);
    await expect(
        page
            .locator(".day-total")
            .getByText("If the outage ends", { exact: true }),
    ).not.toHaveClass(/sr-only/);
    await expect(
        section.getByText("— means no value.", { exact: true }),
    ).toBeVisible();
});

test("a quarter-hour forecast hour missing a 15-minute slot fills the gap as missing", async ({
    page,
}) => {
    await mockApi(page);
    await page.route("**/plants/21/forecast/**", (route) =>
        route.fulfill({
            json: answer("PlantForecastOutput", {
                date: "2026-11-11",
                timezone: "Europe/Istanbul",
                freshness: "fresh",
                issue: {
                    slot_at: "2026-11-11T05:00:00Z",
                    issued_at: "2026-11-11T05:00:00Z",
                },
                result: {
                    start: "2026-11-10T21:00:00.000Z",
                    end: "2026-11-11T21:00:00.000Z",
                    complete: false,
                    resolution_minutes: 15,
                    energy_mwh: null,
                    coverage_fraction: 0.75,
                    quality_flags: [],
                    daylight: {
                        status: "normal",
                        complete: false,
                        energy_mwh: null,
                        coverage_fraction: 0.75,
                        windows: [],
                    },
                    intervals: [
                        {
                            start: "2026-11-11T05:00:00.000Z",
                            end: "2026-11-11T05:15:00.000Z",
                            energy_mwh: 0.5,
                            mean_power_mw: 2,
                            quality_flags: [],
                        },
                        {
                            start: "2026-11-11T05:15:00.000Z",
                            end: "2026-11-11T05:30:00.000Z",
                            energy_mwh: 0.5,
                            mean_power_mw: 2,
                            quality_flags: [],
                        },
                        {
                            start: "2026-11-11T05:45:00.000Z",
                            end: "2026-11-11T06:00:00.000Z",
                            energy_mwh: 0.5,
                            mean_power_mw: 2,
                            quality_flags: [],
                        },
                    ],
                },
                retrospective: null,
                outage_scenario: null,
            }),
        }),
    );

    await page.goto("/app/w/1/plants/11/forecast/?date=2026-11-11");
    const section = page.locator(".interval-section");
    const hourRow = section.locator("tr.forecast-hour-row", {
        hasText: /08:00.09:00/,
    });
    await expect(hourRow.locator(".interval-value")).toHaveText("—");
    await hourRow.locator("button[aria-expanded]").click();
    const missingQuarter = section.locator("tr.forecast-quarter-row", {
        hasText: /08:30.08:45/,
    });
    await expect(missingQuarter.locator(".interval-value")).toHaveText("—");
});

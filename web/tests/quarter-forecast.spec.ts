import { readFile } from "node:fs/promises";
import Papa from "papaparse";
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
        h === 9 || h === 10 ? 1 + q * 0.5 : 0;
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
            }),
        });
    });

    await page.goto(`/app/w/1/plants/11/forecast/?date=${date}`);
    return requests;
}

test("15-minute forecast renders gapless quarter chart, open-by-default hour table with disclosure, and quarter CSV at 390 px", async ({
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
        "Without full outageWith full outage",
    );
    // Default view shows only the 2 producing hours (09:00-11:00 = 8 quarters), not 06:00-17:00 daylight.
    await expect(page.locator(".chart.quarter .chart-column")).toHaveCount(8);

    // Table heading is "15-minute values" with 2 hour rows open by default over 8 quarter rows.
    const details = page.locator("details.interval-details");
    await expect(details.locator("summary")).toHaveText("15-minute values");
    await expect(details.locator("tr.forecast-hour-row")).toHaveCount(2);
    await expect(details.locator("tr.forecast-quarter-row")).toHaveCount(8);
    // Never nest <details> inside <table>.
    await expect(details.locator("table details")).toHaveCount(0);

    // Hour row total sums unrounded floats (0.25 + 0.375 + 0.5 + 0.625 = 1.750 MWh; outage = 0.875 MWh).
    const firstHour = details.locator("tr.forecast-hour-row").first();
    await expect(firstHour.locator("button[aria-expanded]")).toHaveAttribute(
        "aria-expanded",
        "true",
    );
    await expect(firstHour.locator(".interval-value")).toHaveText([
        "1.750",
        "0.875",
    ]);

    // Collapsing the first hour hides its 4 quarters while keeping the second hour open.
    await firstHour.locator("button[aria-expanded]").click();
    await expect(firstHour.locator("button[aria-expanded]")).toHaveAttribute(
        "aria-expanded",
        "false",
    );
    await expect(details.locator("tr.forecast-quarter-row")).toHaveCount(4);

    // Re-opening restores all 8 quarter rows.
    await firstHour.locator("button[aria-expanded]").click();
    await expect(details.locator("tr.forecast-quarter-row")).toHaveCount(8);

    // Full day renders 96 gapless quarter bars at 390 px with zero horizontal page overflow.
    await page.getByLabel("Show full day").check();
    await expect(page.locator(".chart.quarter .chart-column")).toHaveCount(96);
    const overflow = await page.evaluate(
        () =>
            document.documentElement.scrollWidth >
            document.documentElement.clientWidth,
    );
    expect(overflow).toBe(false);

    // Forecast CSV exports one row per quarter with local offset timestamps and zero subtotal rows.
    const download = page.waitForEvent("download");
    await page
        .getByRole("button", { name: "Download CSV", exact: true })
        .click();
    const parsed = Papa.parse<Record<string, string>>(
        await readFile(await (await download).path(), "utf8"),
        { header: true, skipEmptyLines: true },
    );
    expect(parsed.data).toHaveLength(96);
    expect(parsed.data[0]).toMatchObject({
        Start: "2026-11-14T00:00:00+03:00",
        End: "2026-11-14T00:15:00+03:00",
    });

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
    await expect(page.locator("details.interval-details > summary")).toHaveText(
        "15 dakikalık değerler",
    );
    const borderWidth = await page
        .locator(".chart.outlined.quarter .chart-column > .positive")
        .first()
        .evaluate((el) => getComputedStyle(el).borderLeftWidth);
    expect(borderWidth).toBe("1px");

    // Fallback day whose issue holds only "60" stays hourly with no notice.
    await openQuarterForecast(page, { resolution: 60, language: "en" });
    await expect(page.locator(".chart.quarter")).toHaveCount(0);
    await expect(page.locator("details.interval-details > summary")).toHaveText(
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
    });
    await page.getByLabel("Show full day").check();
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
    });
    await page.getByLabel("Show full day").check();
    await expect(page.locator(".chart.quarter .chart-column")).toHaveCount(100);
    await expect(page.locator("tr.forecast-hour-row")).toHaveCount(25);
    const tableText = await page
        .locator("table.forecast-interval-table")
        .innerText();
    expect(tableText).toContain("02:00 (UTC+2)–02:00 (UTC+1)");
    expect(tableText).toContain("02:00 (UTC+1)–03:00 (UTC+1)");
});

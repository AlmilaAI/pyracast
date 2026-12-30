import { expect, test, type Page } from "@playwright/test";
import { planColumn } from "../src/features/forecast/day-forecast";
import type { Forecast } from "../src/lib/api";
import { accessibilityViolations } from "./support/accessibility";
import { test as browserTest } from "./support/test";
import * as ws from "./support/workspace";

const HOUR = 3_600_000;
const DAY = "2026-11-15";
const iso = (ms: number) => new Date(ms).toISOString();

function dayForecast(
    date: string,
    at: (h: number, q: number) => number | null,
    step: 15 | 60 = 60,
): Forecast {
    const start = Date.parse(`${date}T00:00:00+03:00`);
    const perHour = 60 / step;
    const stepMs = step * 60_000;
    const windows = [
        { start: iso(start + 7 * HOUR), end: iso(start + 17 * HOUR) },
    ];
    const intervals = Array.from({ length: 24 * perHour }, (_, i) => {
        const energy = at(Math.floor(i / perHour), i % perHour);
        return {
            start: iso(start + i * stepMs),
            end: iso(start + (i + 1) * stepMs),
            mean_power_mw: energy == null ? null : energy * perHour,
            energy_mwh: energy,
        };
    });
    return ws.answer("PlantForecastOutput", {
        date,
        timezone: "Europe/Istanbul",
        freshness: "fresh",
        configuration_id: 31,
        forecast_reasons: [],
        outage_scenario: null,
        result: {
            start: iso(start),
            end: iso(start + 24 * HOUR),
            resolution_minutes: step,
            complete: true,
            energy_mwh: 20,
            daylight: { status: "normal", complete: true, windows },
            intervals,
        },
    }) as Forecast;
}

test("planColumn formats 24 hourly MWh values, night 0, outages, quarter sums and kWh conversion", () => {
    const base = dayForecast(DAY, (h) =>
        h < 7 || h > 16 ? null : h === 11 ? 12.5 : h === 12 ? 1234.5678 : 0,
    );
    const out = dayForecast(DAY, (h) =>
        h < 7 || h > 16 ? null : h === 12 ? 1234.5678 : 0,
    ).result!;
    const stopped: Forecast = {
        ...base,
        outage_scenario: {
            status: "planned",
            evaluated_at: "2026-11-14T10:00:00Z",
            incident_revision_ids: [],
            incidents: [],
            result: out,
        },
    };
    const tr = planColumn(stopped, ws.licensed100MwUnits, "tr")!.split("\n");
    expect(tr).toHaveLength(24);
    expect([tr[0], tr[11], tr[12], tr[23]]).toEqual([
        "0,000",
        "0,000",
        "1234,568",
        "0,000",
    ]);
    expect(
        planColumn(stopped, ws.licensed100MwUnits, "en")!.split("\n")[12],
    ).toBe("1234.568");
    const q = dayForecast(
        DAY,
        (h, i) => (h === 7 && i >= 1 ? 0.05 : h === 12 ? 0.1125 : 0),
        15,
    );
    const kwh = planColumn(q, ws.unlicensed800KwUnits, "tr")!.split("\n");
    expect(kwh).toHaveLength(24);
    expect([kwh[0], kwh[7], kwh[12]]).toEqual(["0,000", "0,150", "0,450"]);
    // Exact decimal addition avoids IEEE-754 half-way underflow (3 * 0.141 + 0.1415 = 0.5645 -> 0,565).
    const boundary = dayForecast(
        DAY,
        (h, i) => (h === 12 ? (i === 3 ? 0.1415 : 0.141) : 0),
        15,
    );
    expect(
        planColumn(boundary, ws.licensed100MwUnits, "tr")!.split("\n")[12],
    ).toBe("0,565");
});

test("planColumn returns null when a sunlit hour or quarter is missing or daylight is empty", () => {
    const mwh = ws.licensed100MwUnits;
    const missHour = dayForecast(DAY, (h) => (h === 12 ? null : 1));
    const missQuarter = dayForecast(
        DAY,
        (h, q) => (h === 12 && q === 2 ? null : 0.2),
        15,
    );
    const empty = dayForecast(DAY, () => null);
    empty.result!.daylight!.windows = [];
    expect(planColumn(missHour, mwh, "en")).toBeNull();
    expect(planColumn(missQuarter, mwh, "en")).toBeNull();
    expect(planColumn(empty, mwh, "en")).toBeNull();
});

const readCopied = (page: Page) =>
    page.evaluate(() => (window as Window & { __c?: string[] }).__c ?? []);

async function openForecast(
    page: Page,
    {
        lang = "tr",
        units = ws.licensed100MwUnits,
        date = DAY,
        missing = false,
    } = {},
) {
    await page.clock.setFixedTime(new Date("2026-11-14T11:00:00Z"));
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
        plant: { ...ws.plant, display_units: units },
        reminder: null,
    };
    const body = dayForecast(date, (h) =>
        missing && h === 12 ? null : h === 12 ? 12.5 : 0,
    );
    await page.route("**/api/session/", (r) => r.fulfill({ json: session }));
    await page.route("**/api/tenants/1/sites/", (r) =>
        r.fulfill({ json: ws.paged([site]) }),
    );
    await page.route("**/plants/21/forecast/**", (r) =>
        r.fulfill({ json: body }),
    );
    await page.goto(`/app/w/1/plants/11/forecast/?date=${date}`);
    const title = lang === "tr" ? "Üretim tahmini" : "Production forecast";
    await expect(
        page.getByRole("heading", { name: title, exact: true }),
    ).toBeVisible();
}

browserTest(
    "copies 24 hourly MWh values via keyboard in Turkish and fits 390px cleanly",
    async ({ page }) => {
        await openForecast(page);
        await page.setViewportSize({ width: 390, height: 844 });
        const btn = page.getByRole("button", {
            name: "24 saati kopyala (MWh)",
            exact: true,
        });
        await btn.focus();
        await page.keyboard.press("Enter");
        const ok =
            "15 Kasım 2026 için 24 saatlik değer kopyalandı (00:00–23:00, MWh).";
        await expect(page.getByText(ok, { exact: true })).toBeVisible();
        expect((await readCopied(page))[0]!.split("\n")[12]).toBe("12,500");
        const fits = await page.evaluate(
            () => document.documentElement.scrollWidth <= window.innerWidth,
        );
        expect(fits).toBe(true);
        expect(await accessibilityViolations(page)).toEqual([]);
    },
);

browserTest(
    "missing sunlit hour copies nothing; hidden on today and unlicensed plants",
    async ({ page }) => {
        await openForecast(page, { lang: "en", missing: true });
        const btn = page.getByRole("button", {
            name: "Copy 24 hours (MWh)",
            exact: true,
        });
        await btn.click();
        const msg = "Nothing was copied because some hours have no value.";
        const alert = page.getByRole("alert").filter({ hasText: msg });
        await expect(alert).toBeVisible();
        await expect(alert).toBeFocused();
        expect(await readCopied(page)).toEqual([]);

        await openForecast(page, { lang: "en", date: "2026-11-14" });
        await expect(btn).toHaveCount(0);
        const kwh = ws.unlicensed800KwUnits;
        await openForecast(page, { lang: "en", units: kwh });
        await expect(btn).toHaveCount(0);
    },
);

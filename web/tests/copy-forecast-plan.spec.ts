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

function copyText(...args: Parameters<typeof planColumn>) {
    const plan = planColumn(...args);
    return plan.kind === "ready" ? plan.text : null;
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
    const tr = copyText(stopped, ws.licensed100MwUnits, "tr")!.split("\n");
    expect(tr).toHaveLength(24);
    expect([tr[0], tr[11], tr[12], tr[23]]).toEqual([
        "0,000",
        "0,000",
        "1234,568",
        "0,000",
    ]);
    expect(
        copyText(stopped, ws.licensed100MwUnits, "en")!.split("\n")[12],
    ).toBe("1234.568");
    const q = dayForecast(
        DAY,
        (h, i) => (h === 7 && i >= 1 ? 0.05 : h === 12 ? 0.1125 : 0),
        15,
    );
    const kwh = copyText(q, ws.unlicensed800KwUnits, "tr")!.split("\n");
    expect(kwh).toHaveLength(24);
    expect([kwh[0], kwh[7], kwh[12]]).toEqual(["0,000", "0,150", "0,450"]);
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
    expect(copyText(missHour, mwh, "en")).toBeNull();
    expect(copyText(missQuarter, mwh, "en")).toBeNull();
    expect(copyText(empty, mwh, "en")).toBeNull();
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
        missingEdges = false,
        duplicate = 0,
        repeatedHour = false,
    } = {},
) {
    await page.clock.setFixedTime(
        new Date(
            repeatedHour ? "2027-10-30T11:00:00Z" : "2026-11-14T11:00:00Z",
        ),
    );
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
    if (duplicate) {
        body.result = dayForecast(
            date,
            () => 1,
            duplicate === 15 ? 15 : 60,
        ).result;
        const rows = body.result!.intervals!;
        const i = (12 * 60) / duplicate;
        rows.splice(i, 0, rows[i]!);
    }
    if (repeatedHour) {
        body.timezone = "Europe/Berlin";
        const start = Date.parse(date + "T00:00:00+02:00");
        const result = body.result!;
        result.intervals = Array.from({ length: 25 }, (_, i) => ({
            start: iso(start + i * HOUR),
            end: iso(start + (i + 1) * HOUR),
            energy_mwh: i === 3 ? null : 1,
            mean_power_mw: i === 3 ? null : 1,
        }));
        result.daylight = { status: "polar_day", windows: [] };
    }
    if (missingEdges)
        body.result!.intervals = body.result!.intervals!.filter(
            (_, i) => i !== 7 && i !== 16,
        );
    await page.route("**/api/session/", (r) => r.fulfill({ json: session }));
    await page.route("**/api/tenants/1/sites/", (r) =>
        r.fulfill({ json: ws.paged([site]) }),
    );
    await page.route("**/plants/21/forecast/**", (r) =>
        r.fulfill({ json: body }),
    );
    await page.goto(`/app/w/1/plants/11/forecast/?date=${date}`);
    await expect(page.locator("section.panel h2").first()).toBeVisible();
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
        await expect(
            page.locator('[aria-live="polite"]').filter({ hasText: ok }),
        ).toBeVisible();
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
        await expect(btn).toBeDisabled();
        await expect(btn).toHaveAccessibleDescription(/12:00–13:00/);
        await page
            .getByRole("link", { name: "Go to missing hour" })
            .press("Enter");
        const gap = page.locator("td:focus");
        await expect(gap).toContainText("—");
        await expect(gap).toBeFocused();
        expect(await readCopied(page)).toEqual([]);

        await openForecast(page, { lang: "en", date: "2026-11-14" });
        await expect(btn).toHaveCount(0);
        const kwh = ws.unlicensed800KwUnits;
        await openForecast(page, { lang: "en", units: kwh });
        await expect(btn).toHaveCount(0);
    },
);

test("copy distinguishes confirmed polar night, missing metadata, nonfinite energy and a clock change", () => {
    const night = dayForecast(DAY, () => null);
    night.result!.daylight = { status: "polar_night", windows: [] };
    expect(copyText(night, ws.licensed100MwUnits, "en")?.split("\n")).toEqual(
        Array(24).fill("0.000"),
    );
    const unknown = dayForecast(DAY, () => 0);
    delete unknown.result!.daylight;
    expect(copyText(unknown, ws.licensed100MwUnits, "en")).toBeNull();
    expect(
        copyText(
            dayForecast(DAY, (h) => (h === 9 ? Infinity : 0)),
            ws.licensed100MwUnits,
            "en",
        ),
    ).toBeNull();
    for (const date of ["2026-03-29", "2026-10-25"]) {
        const day = dayForecast(date, () => 1);
        day.timezone = "Europe/Berlin";
        expect(copyText(day, ws.licensed100MwUnits, "en")).toBeNull();
    }
});

browserTest(
    "an unavailable or rejected clipboard leaves a prior plan alone",
    async ({ page }) => {
        await openForecast(page, { lang: "en" });
        const copy = page.getByRole("button", { name: "Copy 24 hours (MWh)" });
        await page.evaluate(() => {
            (window as Window & { __c?: string[] }).__c!.push("prior");
            navigator.clipboard.writeText = () =>
                Promise.reject(new Error("blocked"));
        });
        await copy.click();
        await expect(
            page.getByText(/The clipboard may still contain an earlier plan/),
        ).toBeVisible();
        await page.evaluate(() =>
            Object.defineProperty(navigator, "clipboard", { value: undefined }),
        );
        await copy.click();
        await expect(
            page.getByText(/The clipboard may still contain an earlier plan/),
        ).toBeVisible();
        expect(await readCopied(page)).toEqual(["prior"]);
    },
);

browserTest(
    "both absent daylight edges reserve a patterned slot and the keyboard jump focuses the first",
    async ({ page }) => {
        await openForecast(page, { missingEdges: true });
        const copy = page.getByRole("button", {
            name: "24 saati kopyala (MWh)",
        });
        await expect(copy).toBeDisabled();
        await expect(copy).toHaveAccessibleDescription(
            /07:00–08:00 tahmini eksik. 24 saat kopyalanamaz. 1 saat daha eksik/,
        );
        const gaps = page.locator(".chart-column.missing");
        await expect(gaps).toHaveCount(2);
        // The pattern lies above the bars, so a gap of a trial shows over a full one too.
        for (const gap of await gaps.all())
            expect(
                await gap.evaluate(
                    (e) => getComputedStyle(e, "::after").backgroundImage,
                ),
            ).toContain("repeating-linear-gradient");
        await expect(
            page.getByText("Eksik tahmin", { exact: true }),
        ).toBeVisible();
        await page
            .getByRole("link", { name: "Eksik saate git" })
            .press("Enter");
        const focused = page.locator("td:focus");
        await expect(focused).toContainText("—");
        // The hours are the columns of a wide table.
        const column = await focused.evaluate(
            (cell) => (cell as HTMLTableCellElement).cellIndex,
        );
        await expect(
            page
                .locator(".forecast-interval-table thead")
                .locator("th")
                .nth(column),
        ).toContainText("07:00");
        await expect(focused).toBeInViewport();
        expect(await readCopied(page)).toEqual([]);
    },
);

test("copy fills only the missing night quarters and preserves recorded energy", () => {
    const day = dayForecast(
        DAY,
        (hour, q) => (hour === 6 ? (q === 3 ? 0.125 : null) : 1),
        15,
    );
    const result = day.result!;
    result.intervals = result.intervals!.filter((_, i) => i !== 24);
    expect(copyText(day, ws.licensed100MwUnits, "en")?.split("\n")[6]).toBe(
        "0.125",
    );
    result.daylight!.windows![0]!.start = iso(
        Date.parse(result.start!) + 6 * HOUR,
    );
    expect(copyText(day, ws.licensed100MwUnits, "en")).toBeNull();
});

for (const duplicate of [15, 60])
    browserTest(
        `a duplicate ${duplicate} minute interval has one gap target and a patterned chart slot`,
        async ({ page }) => {
            await openForecast(page, { lang: "en", duplicate });
            await expect(
                page.getByRole("button", { name: "Copy 24 hours (MWh)" }),
            ).toBeDisabled();
            await expect(page.locator('td[id^="forecast-gap-"]')).toHaveCount(
                1,
            );
            await expect(page.locator(".chart-column.missing")).toHaveCount(1);
        },
    );
browserTest(
    "a repeated gap hour uses the same offset as its table cell",
    async ({ page }) => {
        await openForecast(page, {
            lang: "en",
            date: "2027-10-31",
            repeatedHour: true,
        });
        await expect(
            page.getByRole("button", { name: "Copy 24 hours (MWh)" }),
        ).toHaveAccessibleDescription(/02:00 \(UTC\+1\)–03:00 \(UTC\+1\)/);
    },
);

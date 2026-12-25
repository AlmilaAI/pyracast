import { expect, test, type Page } from "./support/test";
import { accessibilityViolations } from "./support/accessibility";
import type { components } from "../src/lib/schema";
import {
    answer,
    firstAccount,
    licensed100MwUnits,
    mockApi,
    ownSiteRegime,
    paged,
    plant,
    region,
    sessionIdentity,
    unlicensed800KwUnits,
    type Mock,
} from "./support/workspace";

type Schemas = components["schemas"];
type ForecastResult = Schemas["PlantForecastResultOutput"];
type Regime = Mock<Schemas["PlantOutput"]>["regime"];

const HOUR_MS = 3_600_000;
const QUARTER_MS = 15 * 60_000;
const TODAY = "2026-11-14";
const TOMORROW = "2026-11-15";
const DAY_AFTER = "2026-11-16";
const PLANT_PATH = "/app/w/1/plants/11";

const licensedRegime: Regime = {
    revision: 1,
    rows: [
        {
            entry: 1,
            first_day: "2026-01-01",
            state: "current",
            licence_kind: "licensed",
            licence_power_mwe: 50,
            connection_power_mw: 50,
            seller: "self",
            seller_other: null,
            scheme: "market",
            scheme_ends_on: null,
            purchase_start: null,
            grid_level: "transmission",
            feeds_consumer_at_connection_point: null,
            field_sources: {},
            warnings: [],
        },
    ],
};

const transmissionUnlicensedRegime: Regime = {
    revision: 1,
    rows: [
        {
            ...ownSiteRegime!.rows![0]!,
            grid_level: "transmission",
            feeds_consumer_at_connection_point: false,
        },
    ],
};

function dayStartMs(date: string): number {
    return Date.parse(`${date}T00:00:00+03:00`);
}

function hourlyForecastResult(
    date: string,
    energyAt: (hour: number) => number | null,
    limitMw = 50,
): ForecastResult {
    const startMs = dayStartMs(date);
    return {
        start: new Date(startMs).toISOString(),
        end: new Date(startMs + 24 * HOUR_MS).toISOString(),
        resolution_minutes: 60,
        complete: true,
        limit_mw: limitMw,
        energy_mwh: 100,
        daylight: {
            status: "normal",
            complete: true,
            energy_mwh: 100,
            windows: [
                {
                    start: new Date(startMs + 7 * HOUR_MS).toISOString(),
                    end: new Date(startMs + 17 * HOUR_MS).toISOString(),
                },
            ],
        },
        intervals: Array.from({ length: 24 }, (_, hour) => {
            const energy = energyAt(hour);
            return {
                start: new Date(startMs + hour * HOUR_MS).toISOString(),
                end: new Date(startMs + (hour + 1) * HOUR_MS).toISOString(),
                mean_power_mw: energy,
                energy_mwh: energy,
            };
        }),
    };
}

function quarterForecastResult(
    date: string,
    energyAt: (hour: number, quarter: number) => number | null,
): ForecastResult {
    const startMs = dayStartMs(date);
    const intervals = [];
    for (let hour = 0; hour < 24; hour += 1) {
        for (let quarter = 0; quarter < 4; quarter += 1) {
            const s = startMs + hour * HOUR_MS + quarter * QUARTER_MS;
            const energy = energyAt(hour, quarter);
            intervals.push({
                start: new Date(s).toISOString(),
                end: new Date(s + QUARTER_MS).toISOString(),
                mean_power_mw: energy == null ? null : energy * 4,
                energy_mwh: energy,
            });
        }
    }
    return {
        start: new Date(startMs).toISOString(),
        end: new Date(startMs + 24 * HOUR_MS).toISOString(),
        resolution_minutes: 15,
        complete: true,
        limit_mw: 0.8,
        energy_mwh: 2.5,
        daylight: {
            status: "normal",
            complete: true,
            energy_mwh: 2.5,
            windows: [
                {
                    start: new Date(
                        startMs + 7 * HOUR_MS + 20 * 60_000,
                    ).toISOString(),
                    end: new Date(
                        startMs + 16 * HOUR_MS + 40 * 60_000,
                    ).toISOString(),
                },
            ],
        },
        intervals,
    };
}

async function installClipboardSpy(page: Page, fail = false) {
    await page.addInitScript((shouldFail: boolean) => {
        const log: string[] = [];
        (window as Window & { __copiedLog?: string[] }).__copiedLog = log;
        Object.defineProperty(navigator, "clipboard", {
            configurable: true,
            value: {
                writeText: (text: string) => {
                    if (shouldFail)
                        return Promise.reject(new Error("Clipboard denied"));
                    log.push(text);
                    return Promise.resolve();
                },
            },
        });
    }, fail);
}

async function copiedLog(page: Page): Promise<string[]> {
    return page.evaluate(
        () => (window as Window & { __copiedLog?: string[] }).__copiedLog ?? [],
    );
}

async function openForecastPage(
    page: Page,
    {
        language = "en",
        timezone = "Europe/Istanbul",
        regime = licensedRegime,
        displayUnits = licensed100MwUnits,
        forecastInterval = 60,
        date = TOMORROW,
        forecastFor = (day: string) => ({
            result: hourlyForecastResult(day, (hour) =>
                hour === 11 ? 12.5 : hour === 12 ? 55 : 0,
            ),
            outage_scenario: {
                status: "planned" as const,
                evaluated_at: "2026-11-14T10:00:00Z",
                incident_revision_ids: [],
                incidents: [],
                result: hourlyForecastResult(day, (hour) =>
                    hour === 11 ? 0 : hour === 12 ? 55 : 0,
                ),
            },
        }),
    }: {
        language?: "en" | "tr";
        timezone?: string;
        regime?: Regime;
        displayUnits?: Schemas["DisplayUnitsOutput"];
        forecastInterval?: 15 | 60;
        date?: string;
        forecastFor?: (day: string) => {
            result: ForecastResult;
            outage_scenario?: Schemas["OutageScenarioOutput"] | null;
        };
    } = {},
) {
    await page.clock.setFixedTime(new Date("2026-11-14T11:00:00Z"));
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
                    plant: {
                        ...plant,
                        regime,
                        display_units: displayUnits,
                        forecast_interval_minutes: forecastInterval,
                    },
                    reminder: null,
                },
            ]),
        }),
    );
    await page.route("**/plants/21/forecast/**", (route) => {
        const requested =
            new URL(route.request().url()).searchParams.get("date") ?? date;
        const payload = forecastFor(requested);
        return route.fulfill({
            json: answer("PlantForecastOutput", {
                date: requested,
                timezone,
                freshness: "fresh",
                configuration_id: 31,
                result: payload.result,
                outage_scenario: payload.outage_scenario ?? null,
                forecast_reasons: [],
            }),
        });
    });
    await page.goto(`${PLANT_PATH}/forecast/?date=${date}`);
    await expect(
        page.getByRole("heading", {
            name: language === "tr" ? "Üretim tahmini" : "Production forecast",
            exact: true,
        }),
    ).toBeVisible();
}

for (const language of ["en", "tr"] as const) {
    const tr = language === "tr";
    const copyName = tr ? "24 saati kopyala (MWh)" : "Copy 24 hours (MWh)";
    const copiedText = tr
        ? "15 Kasım 2026 için 24 saatlik değer kopyalandı (00:00–23:00, MWh)."
        : "Copied 24 hourly values for 15 Nov 2026 (00:00–23:00, MWh).";

    test(`copies 24 hourly MWh values with outages and plant limit in ${language}, keyboard accessible at 1280px and 390px`, async ({
        page,
    }) => {
        await installClipboardSpy(page);
        await openForecastPage(page, { language });

        const button = page.getByRole("button", {
            name: copyName,
            exact: true,
        });
        await expect(button).toBeVisible();

        // Trigger via keyboard to verify keyboard operability.
        await button.focus();
        await page.keyboard.press("Enter");

        const status = page.getByText(copiedText, { exact: true });
        await expect(status).toBeVisible();

        const writes = await copiedLog(page);
        expect(writes).toHaveLength(1);
        const lines = writes[0]!.split("\n");
        expect(lines).toHaveLength(24);
        expect(lines[0]).toBe("0");
        expect(lines[11]).toBe("0"); // full outage applied
        expect(lines[12]).toBe(tr ? "50,000" : "50.000"); // capped at 50 MW limit
        expect(lines[23]).toBe("0");

        for (const width of [1280, 390]) {
            await page.setViewportSize({ width, height: 844 });
            await expect(button).toBeVisible();
            await expect(status).toBeVisible();
            expect(
                await page.evaluate(
                    () =>
                        document.documentElement.scrollWidth <=
                        window.innerWidth,
                ),
            ).toBe(true);
            expect(await accessibilityViolations(page)).toEqual([]);
        }
    });
}

test("quarter-hour transmission-connected unlicensed plant showing kWh copies 24 hourly MWh values", async ({
    page,
}) => {
    await installClipboardSpy(page);
    await openForecastPage(page, {
        language: "tr",
        regime: transmissionUnlicensedRegime,
        displayUnits: unlicensed800KwUnits,
        forecastInterval: 15,
        forecastFor: (day) => ({
            result: quarterForecastResult(day, (hour, quarter) => {
                if (hour === 7) return quarter >= 2 ? 0.05 : 0; // 0.100 MWh
                if (hour === 12) return 0.1125; // 0.450 MWh (= 450 kWh on screen)
                return 0;
            }),
        }),
    });

    const button = page.getByRole("button", {
        name: "24 saati kopyala (MWh)",
        exact: true,
    });
    await expect(button).toBeVisible();
    await button.click();

    await expect(
        page.getByText(
            "15 Kasım 2026 için 24 saatlik değer kopyalandı (00:00–23:00, MWh).",
            { exact: true },
        ),
    ).toBeVisible();

    const writes = await copiedLog(page);
    expect(writes).toHaveLength(1);
    const lines = writes[0]!.split("\n");
    expect(lines).toHaveLength(24);
    expect(lines[0]).toBe("0");
    expect(lines[7]).toBe("0,100");
    expect(lines[12]).toBe("0,450");
    expect(lines[23]).toBe("0");
});

test("missing daylight hour copies nothing, explains why in a focused alert, and clears on day change", async ({
    page,
}) => {
    await installClipboardSpy(page);
    await openForecastPage(page, {
        language: "en",
        forecastFor: (day) => ({
            result: hourlyForecastResult(day, (hour) =>
                day === TOMORROW && hour === 12 ? null : hour === 12 ? 10 : 0,
            ),
        }),
    });

    await page
        .getByRole("button", { name: "Copy 24 hours (MWh)", exact: true })
        .click();

    const alert = page.getByRole("alert").filter({
        hasText: "Nothing was copied because some hours have no value.",
    });
    await expect(alert).toBeVisible();
    await expect(alert).toBeFocused();
    expect(await copiedLog(page)).toEqual([]);

    // Moving to the next day (complete) clears the stale alert and copies cleanly.
    await page.getByLabel("Day", { exact: true }).fill(DAY_AFTER);
    await expect(alert).toHaveCount(0);
    await page
        .getByRole("button", { name: "Copy 24 hours (MWh)", exact: true })
        .click();
    await expect(
        page.getByText(
            "Copied 24 hourly values for 16 Nov 2026 (00:00–23:00, MWh).",
            { exact: true },
        ),
    ).toBeVisible();
    expect((await copiedLog(page))[0]!.split("\n")[12]).toBe("10.000");
});

test("clipboard failure reports an alert and focuses it", async ({ page }) => {
    await installClipboardSpy(page, true);
    await openForecastPage(page, { language: "en" });

    await page
        .getByRole("button", { name: "Copy 24 hours (MWh)", exact: true })
        .click();

    const alert = page.getByRole("alert").filter({
        hasText: "Could not copy to clipboard. Try again.",
    });
    await expect(alert).toBeVisible();
    await expect(alert).toBeFocused();
});

test("hides the copy button on today, past days, distribution unlicensed plants and outside Turkey", async ({
    page,
}) => {
    const copyButton = page.getByRole("button", {
        name: "Copy 24 hours (MWh)",
        exact: true,
    });

    await openForecastPage(page, { date: TODAY });
    await expect(copyButton).toHaveCount(0);

    await page.getByLabel("Day", { exact: true }).fill("2026-11-13");
    await expect(
        page.getByRole("button", { name: "Download Excel", exact: true }),
    ).toBeVisible();
    await expect(copyButton).toHaveCount(0);

    await openForecastPage(page, {
        regime: ownSiteRegime,
        displayUnits: unlicensed800KwUnits,
        date: TOMORROW,
    });
    await expect(
        page.getByRole("button", { name: "Download Excel", exact: true }),
    ).toBeVisible();
    await expect(copyButton).toHaveCount(0);

    await openForecastPage(page, {
        timezone: "Europe/Berlin",
        regime: licensedRegime,
        date: TOMORROW,
    });
    await expect(
        page.getByRole("button", { name: "Download Excel", exact: true }),
    ).toBeVisible();
    await expect(copyButton).toHaveCount(0);
});

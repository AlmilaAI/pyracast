import type { Page } from "@playwright/test";
import type { components } from "@/lib/schema";
import { comparisonHour, plantPath } from "./support/forecast-series";
import { expect, test } from "./support/test";
import {
    answer,
    defaultDisplayUnits,
    mockApi,
    paged,
    plant,
    region,
    sessionIdentity,
    unlicensed800KwUnits,
} from "./support/workspace";

type Schemas = components["schemas"];
type Forecast = Schemas["PlantForecastOutput"];
type Hours = readonly (number | null)[];
type ComparedHour = {
    output: number | null;
    forecast: number;
    plan: number | null;
} & Partial<Schemas["PerformanceHour"]>;

const TODAY = "2027-01-05";
const TOMORROW = "2027-01-06";
const YESTERDAY = "2027-01-04";
const AFTER_DEADLINE = "2027-01-05T13:10:00Z"; // 16:10 in Istanbul
const FIRST_HOUR = 9;
const HOUR = 3_600_000;

const midnight = (date: string) => Date.parse(`${date}T00:00:00+03:00`);
const at = (date: string, hour: number) =>
    new Date(midnight(date) + hour * HOUR).toISOString();
const sum = (values: Hours) =>
    values.reduce<number>((total, value) => total + (value ?? 0), 0);

/** The answer of the forecast page for a day whose sun hours start at 09:00. */
function forecastDay(
    date: string,
    now: string,
    forecast: Hours,
    {
        plan,
        output,
        quarters = false,
        ...rest
    }: {
        plan?: {
            kind: NonNullable<Forecast["reference"]>["kind"];
            hours: Hours;
        };
        output?: Hours;
        quarters?: boolean;
    } & Partial<Forecast> = {},
) {
    const steps = quarters ? 4 : 1;
    const complete = forecast.every((value) => value != null);
    const hour = (index: number) => at(date, FIRST_HOUR + index);
    return answer("PlantForecastOutput", {
        date,
        timezone: region.timezone,
        plant_id: 21,
        freshness: "fresh",
        configuration_id: 31,
        forecast_reasons: [],
        as_of: now,
        answered_at: now,
        kgup_eligible: true,
        inverter_capacity_mw: 10,
        issue: {
            slot_at: "2027-01-05T06:00:00Z",
            issued_at: "2027-01-05T06:12:00Z",
        },
        result: {
            complete,
            resolution_minutes: 60 / steps,
            energy_mwh: complete ? sum(forecast) : null,
            daylight: {
                status: "normal",
                complete,
                energy_mwh: complete ? sum(forecast) : null,
                windows: [{ start: hour(0), end: hour(forecast.length) }],
            },
            intervals: forecast.flatMap((value, index) =>
                Array.from({ length: steps }, (_, step) => ({
                    start: hour(index + step / steps),
                    end: hour(index + (step + 1) / steps),
                    mean_power_mw: value,
                    energy_mwh: value === null ? null : value / steps,
                })),
            ),
        },
        reference: plan && {
            kind: plan.kind,
            at: at(date, -9),
            hours: plan.hours.map((energy, index) => ({
                start: hour(index),
                energy_mwh: energy,
                delta_mwh:
                    energy === null || forecast[index] == null
                        ? null
                        : forecast[index] - energy,
            })),
        },
        actual_hours: output?.flatMap((energy, index) =>
            energy === null
                ? []
                : [
                      {
                          start: hour(index),
                          end: hour(index + 1),
                          energy_mwh: energy,
                          provisional: false,
                      },
                  ],
        ),
        plan_deadlines: {
            sale: at(date, -11.5),
            plan: at(date, -8.5),
            intraday_open: at(date, -6),
            day_start: at(date, 0),
            revision_minutes: 30,
            intraday_minutes: 60,
        },
        ...rest,
    });
}

async function openDay(
    page: Page,
    date: string,
    respond: () => unknown,
    {
        now = AFTER_DEADLINE,
        language = "tr",
        units = defaultDisplayUnits,
        width = 1440,
        runs = false,
        compared,
    }: {
        now?: string;
        language?: "tr" | "en";
        units?: typeof defaultDisplayUnits;
        width?: number;
        runs?: boolean;
        compared?: ComparedHour[];
    } = {},
) {
    await page.setViewportSize({ width, height: 900 });
    if (runs) await page.clock.install({ time: new Date(now) });
    else await page.clock.setFixedTime(new Date(now));
    const account = await mockApi(page);
    await page.route("**/api/session/", (route) =>
        route.fulfill({
            json: { ...sessionIdentity(account.current), language },
        }),
    );
    await page.route("**/api/tenants/1/sites/", (route) =>
        route.fulfill({
            json: paged([
                { ...region, plant: { ...plant, display_units: units } },
            ]),
        }),
    );
    await page.route("**/plants/21/forecast/?**", (route) =>
        route.fulfill({ json: respond() }),
    );
    if (compared) await producedDay(page, date, compared);
    await page.goto(`${plantPath}/forecast/?date=${date}`);
}

async function producedDay(page: Page, date: string, hours: ComparedHour[]) {
    await page.route("**/plants/21/performance/**", (route) =>
        route.fulfill({
            json: answer("PerformanceOutput", {
                start_date: date,
                end_date: date,
                timezone: region.timezone,
                display_units: defaultDisplayUnits,
                comparison_interval_minutes: 60,
                days: [
                    {
                        date,
                        reason: null,
                        compared_intervals: hours.length,
                        hours: hours.map(
                            ({ output, forecast, plan, ...told }, index) => ({
                                ...comparisonHour(
                                    date,
                                    FIRST_HOUR + index,
                                    forecast,
                                    output,
                                    { planned: plan },
                                ),
                                ...told,
                            }),
                        ),
                    },
                ],
            } as never),
        }),
    );
}

const panel = (page: Page) => page.locator("section.panel");
const totals = (page: Page) => page.locator(".day-totals");
const copyButton = (page: Page) =>
    page.getByRole("button", { name: "24 saati kopyala (MWh)" });

test("yesterday shows its output against the KGÜP although its forecast is older than the day", async ({
    page,
}) => {
    const compared = [
        { output: 4, forecast: 5, plan: 6 },
        { output: 3, forecast: 2, plan: 3 },
    ];
    // The forecast of a past day is read as of its cutoff, the evening before the day.
    await openDay(
        page,
        YESTERDAY,
        () =>
            forecastDay(YESTERDAY, AFTER_DEADLINE, [5, 2], {
                freshness: "archived",
                as_of: at(YESTERDAY, -9),
                plan_deadlines: null,
            }),
        { compared },
    );
    await expect(
        page.getByRole("heading", { name: "Dün, 4 Ocak Pazartesi" }),
    ).toBeVisible();
    await expect(totals(page)).toContainText(/Üretim\s*7,000/);
    await expect(totals(page)).toContainText(/KGÜP.*9,000.*Fark.*−2,000/);
    await expect(totals(page)).toContainText(/Tahmin.*7,000.*Fark.*0,000/);
    await expect(
        page.getByRole("rowheader", { name: "Üretim", exact: true }),
    ).toBeVisible();
    await expect(page.locator(".forecast-changes")).toHaveCount(0);
    await expect(copyButton(page)).toHaveCount(0);
    await expect(
        page.getByRole("link", { name: "Karşılaştırmada aç" }),
    ).toBeVisible();
});

for (const width of [390, 1440])
    test(`copy and Excel wait for a running renewal and say so beside them at ${width} px`, async ({
        page,
    }) => {
        let state: "updating" | "updated" = "updating";
        await openDay(
            page,
            TOMORROW,
            () =>
                forecastDay(TOMORROW, AFTER_DEADLINE, [5, 2], {
                    plan: { kind: "kgup_forecast", hours: [6, 2] },
                    forecast_update: {
                        state,
                        updated_at: "2027-01-05T12:40:00Z",
                        late: false,
                    },
                }),
            { width },
        );
        const excel = page.getByRole("button", { name: "Excel indir" });
        const reason = page.getByText(
            "Yeni tahmin hesaplanıyor; hazır olunca kopyalama ve Excel açılır.",
        );
        await expect(copyButton(page)).toHaveCount(1);
        await expect(excel).toHaveCount(1);
        await expect(copyButton(page)).toBeDisabled();
        await expect(excel).toBeDisabled();
        const button = (await copyButton(page).boundingBox())!;
        const text = (await reason.boundingBox())!;
        expect(text.y).toBeGreaterThan(button.y);
        expect(text.y - (button.y + button.height)).toBeLessThan(60);

        state = "updated";
        await page.reload();
        await expect(copyButton(page)).toBeEnabled();
        await expect(excel).toBeEnabled();
        await expect(reason).toHaveCount(0);
    });

test("a phone names the missing hour beside the copy button and goes to it", async ({
    page,
}) => {
    await openDay(
        page,
        TOMORROW,
        () => forecastDay(TOMORROW, AFTER_DEADLINE, [5, null, 2]),
        { width: 390 },
    );
    await expect(copyButton(page)).toBeDisabled();
    await expect(
        page.getByText("10:00–11:00 tahmini eksik. 24 saat kopyalanamaz."),
    ).toBeVisible();
    await page.getByRole("link", { name: "Eksik saate git" }).click();
    await expect(page.locator("td:focus")).toContainText("—");
    await expect(page.getByText("Eksik tahmin", { exact: true })).toBeVisible();
});

for (const width of [390, 1440])
    test(`a plant with quarter hours draws each hour once, its output and KGÜP to scale, at ${width} px`, async ({
        page,
    }) => {
        await openDay(
            page,
            TODAY,
            () =>
                forecastDay(TODAY, "2027-01-05T07:20:00Z", [2, 4, 5], {
                    quarters: true,
                    output: [3, null, null],
                    plan: { kind: "published", hours: [2, 6, 5] },
                }),
            { now: "2027-01-05T07:20:00Z", width },
        );
        const chart = page.getByRole("img", { name: "Saatlik üretim (MWh)" });
        const bars = chart.locator(".chart-column");
        await expect(bars).toHaveCount(3);
        await expect(bars.first()).toHaveAttribute(
            "title",
            /^09:00 · Üretim 3,000 · KGÜP 2,000, Fark 0,000 MWh$/,
        );
        // The highest figure of the day is the KGÜP of 10:00, so its line fits the scale.
        await expect(page.locator(".chart-values > span")).toHaveText([
            "6",
            "4",
            "2",
        ]);
        const plot = (await chart.boundingBox())!.height;
        const height = async (index: number) =>
            (await bars.nth(index).locator("> div").boundingBox())!.height /
            plot;
        expect(await height(0)).toBeCloseTo(3 / 6, 1);
        expect(await height(1)).toBeCloseTo(4 / 6, 1);
        await expect(chart.locator("svg path")).toHaveCount(2);

        // Its quarters open inside the hour.
        await page.getByRole("button", { name: "10:00–11:00" }).click();
        await expect(page.locator(".forecast-quarter-row")).toHaveCount(4);
        await expect(
            page.locator(".forecast-quarter-row").first(),
        ).toContainText("1,000");
    });

test("a KGÜP hour that is missing keeps both totals apart and counts the shared hours", async ({
    page,
}) => {
    await openDay(page, TOMORROW, () =>
        forecastDay(TOMORROW, AFTER_DEADLINE, [5, 2], {
            plan: { kind: "published", hours: [4, null] },
        }),
    );
    await expect(totals(page)).toContainText(/Güncel tahmin.*7,000/);
    await expect(totals(page)).toContainText(
        /KGÜP.*—.*Fark.*\+1,000.*1\/2 saat/,
    );
    await expect(copyButton(page)).toBeEnabled();
    await expect(panel(page)).not.toContainText("Bazı saatlerin verisi eksik");
});

test("the total of a forecast counts its daylight hours alone, as the email and Excel do", async ({
    page,
}) => {
    const day = forecastDay(TOMORROW, AFTER_DEADLINE, [5, 2, 1]);
    const result = day.result!;
    const { daylight } = result;
    await openDay(page, TOMORROW, () => ({
        ...day,
        result: {
            ...result,
            daylight: {
                ...daylight,
                energy_mwh: 7,
                windows: [{ start: at(TOMORROW, 9), end: at(TOMORROW, 11) }],
            },
        },
    }));
    await expect(totals(page)).toContainText("7,000");
    await expect(totals(page)).not.toContainText("8,000");
});

test("a missing output hour of a past day keeps its KGÜP total", async ({
    page,
}) => {
    const compared = [
        { output: 4, forecast: 5, plan: 6 },
        { output: null, forecast: 2, plan: 3 },
    ];
    await openDay(
        page,
        YESTERDAY,
        () =>
            forecastDay(YESTERDAY, AFTER_DEADLINE, [5, 2], {
                freshness: "archived",
                as_of: at(YESTERDAY, -9),
                plan_deadlines: null,
            }),
        { compared },
    );
    await expect(totals(page)).toContainText(
        /KGÜP.*9,000.*Fark.*−2,000.*1\/2 saat/,
    );
});

test("an answer given earlier never replaces the shown one, whichever forecast it holds", async ({
    page,
}) => {
    const selection = (id: number) => ({
        mode: "auto" as const,
        rule: "latest",
        forecast_id: id,
        options: [],
    });
    let answers = 0;
    await openDay(
        page,
        TOMORROW,
        () => {
            answers += 1;
            return answers === 1
                ? forecastDay(TOMORROW, AFTER_DEADLINE, [5, 2], {
                      selection: selection(8) as never,
                  })
                : forecastDay(TOMORROW, "2027-01-05T13:05:00Z", [1, 1], {
                      selection: selection(7) as never,
                  });
        },
        { runs: true },
    );
    await expect(totals(page)).toContainText("7,000");
    await page.clock.fastForward(300_000);
    await expect.poll(() => answers).toBeGreaterThan(1);
    await expect(totals(page)).toContainText("7,000");
    await expect(totals(page)).not.toContainText("2,000");
});

test("today becomes yesterday at midnight and takes the archived answer", async ({
    page,
}) => {
    const evening = "2027-01-05T20:59:00Z"; // 23:59 in Istanbul
    let past = false;
    await openDay(
        page,
        TODAY,
        () =>
            past
                ? forecastDay(TODAY, "2027-01-05T21:01:00Z", [4, 2], {
                      freshness: "archived",
                      as_of: at(TODAY, -9),
                      plan_deadlines: null,
                  })
                : forecastDay(TODAY, evening, [5, 2], {
                      plan: { kind: "published", hours: [4, 3] },
                  }),
        { now: evening, runs: true },
    );
    await expect(
        page.getByRole("heading", { name: "Bugün, 5 Ocak Salı" }),
    ).toBeVisible();
    past = true;
    await page.clock.fastForward(61_000);
    await expect(
        page.getByRole("heading", { name: "Dün, 5 Ocak Salı" }),
    ).toBeVisible();
    await page.clock.fastForward(300_000);
    await expect(totals(page)).toContainText("6,000");
});

for (const language of ["tr", "en"] as const)
    test(`a plant that files no KGÜP reads no word of it beside a grid limit in ${language}`, async ({
        page,
    }) => {
        await openDay(
            page,
            TOMORROW,
            () =>
                forecastDay(TOMORROW, AFTER_DEADLINE, [0.5, 0.2], {
                    kgup_eligible: false,
                    plan_deadlines: null,
                    day_outages: [
                        {
                            effect: "grid_limit",
                            grid_limit_mw: 0.4,
                            stations_out: [],
                            available_dc_mw: null,
                            starts_at: at(TOMORROW, 9),
                            ends_at: at(TOMORROW, 11),
                        },
                    ] as never,
                }),
            { language, units: unlicensed800KwUnits },
        );
        await expect(
            page.getByText(language === "tr" ? "Şebeke sınırı" : "Grid limit"),
        ).toBeVisible();
        await expect(panel(page)).not.toContainText(/KGÜP|TPYS/);
    });

test("a licensed plant is told to check a grid limit before it changes its KGÜP", async ({
    page,
}) => {
    await openDay(page, TOMORROW, () =>
        forecastDay(TOMORROW, AFTER_DEADLINE, [5, 2], {
            day_outages: [
                {
                    effect: "grid_limit",
                    grid_limit_mw: 4,
                    stations_out: [],
                    available_dc_mw: null,
                    starts_at: at(TOMORROW, 9),
                    ends_at: at(TOMORROW, 11),
                },
            ] as never,
        }),
    );
    await expect(
        page.getByText("KGÜP değişikliğinden önce TPYS’de"),
    ).toBeVisible();
});

const lowPriceStop = (date: string, from: number, to: number) => ({
    effect: "plant_stopped" as const,
    stations_out: [],
    available_dc_mw: null,
    starts_at: at(date, from),
    ends_at: at(date, to),
    low_price: true,
});
const chartStops = (page: Page) =>
    page
        .getByRole("img", { name: /Saatlik üretim|Hourly production/ })
        .getByText(/^(Kesinti|Outage|(fiyat |price )?0 TL)$/);

for (const { language, width, mark, outage } of [
    { language: "tr", width: 390, mark: "fiyat 0 TL", outage: "Kesinti" },
    { language: "en", width: 1440, mark: "price 0 TL", outage: "Outage" },
] as const)
    test(`an hour whose price is zero says so once, in a low-price stop too (${language}, ${width} px)`, async ({
        page,
    }) => {
        await openDay(
            page,
            TOMORROW,
            () =>
                forecastDay(TOMORROW, AFTER_DEADLINE, [5, 6, 0, 0, 0, 2], {
                    zero_price_hours: [10, 11, 12].map((hour) =>
                        at(TOMORROW, hour),
                    ),
                    // The price of 13:00 is low without being zero.
                    day_outages: [lowPriceStop(TOMORROW, 11, 14)],
                }),
            { language, width },
        );
        const header = width === 390 ? "rowheader" : "columnheader";
        const hour = (clock: string) =>
            page.getByRole(header, { name: clock, exact: true });
        for (const clock of ["10:00", "11:00", "12:00"])
            await expect(hour(`${clock} ${mark}`)).toBeVisible();
        for (const clock of ["09:00", "13:00", "14:00"])
            await expect(hour(clock)).toBeVisible();
        await expect(chartStops(page)).toHaveText([mark, outage]);
        await expect(
            page.locator(".chart-column").filter({ hasText: "TL" }),
        ).toHaveCount(0);
        expect(
            await page.evaluate(() => document.documentElement.scrollWidth),
        ).toBeLessThanOrEqual(width);
    });

test("a fault over the hours of a low-price stop draws one band for each hour and keeps its word", async ({
    page,
}) => {
    await openDay(page, TOMORROW, () =>
        forecastDay(TOMORROW, AFTER_DEADLINE, [5, 0, 0, 0, 0, 2], {
            zero_price_hours: [10, 11, 12].map((hour) => at(TOMORROW, hour)),
            day_outages: [
                lowPriceStop(TOMORROW, 10, 14),
                { ...lowPriceStop(TOMORROW, 11, 13), low_price: false },
            ],
        }),
    );
    await expect(chartStops(page)).toHaveText(["fiyat 0 TL", "Kesinti"]);
    const [free, stopped] = await Promise.all(
        [0, 1].map((index) =>
            chartStops(page)
                .nth(index)
                .locator("xpath=ancestor::div[1]")
                .boundingBox(),
        ),
    );
    expect(free!.x + free!.width).toBeLessThanOrEqual(stopped!.x);
    // 11:00 to 14:00 beside 10:00 alone.
    expect(stopped!.width).toBeGreaterThan(2.5 * free!.width);
});

test("a past day at a price of zero keeps the word of a fault and drops that of a low-price stop", async ({
    page,
}) => {
    const produced = { output: 0, forecast: 0, plan: 0, zero_price: true };
    await openDay(
        page,
        YESTERDAY,
        () =>
            forecastDay(YESTERDAY, AFTER_DEADLINE, [5, 0, 0, 0], {
                plan_deadlines: null,
            }),
        {
            width: 390,
            compared: [
                { output: 4, forecast: 5, plan: 6, zero_price: true },
                { ...produced, outage: true, price_stop: true },
                { ...produced, outage: true },
                {
                    ...produced,
                    zero_price: undefined,
                    outage: true,
                    price_stop: true,
                },
            ],
        },
    );
    for (const name of [
        "09:00 fiyat 0 TL",
        "10:00 fiyat 0 TL",
        "11:00 Kesinti fiyat 0 TL",
        "12:00 Kesinti",
    ])
        await expect(
            page.getByRole("rowheader", { name, exact: true }),
        ).toBeVisible();
});

test("the day-ahead sale copies the 24 lot rows separately from the MWh plan", async ({
    page,
}) => {
    const now = at(TODAY, 12);
    const energy = [0.52, 2.33, 4.42, 5.84, 6.11, 5.26, 3.31, 1.14, 0.18];
    const lots = Array.from({ length: 24 }, (_, hour) => {
        const quantity = -(
            [5, 23, 44, 58, 61, 53, 33, 11, 2][hour - FIRST_HOUR] ?? 0
        );
        return [0, 0, quantity, quantity];
    });
    await page
        .context()
        .grantPermissions(["clipboard-read", "clipboard-write"]);
    await openDay(
        page,
        TOMORROW,
        () =>
            forecastDay(TOMORROW, now, energy, {
                offer: {
                    minimum: 273.62,
                    upload: true,
                    grid_unknown: true,
                    levels: [0, 273.61, 273.62, 7500],
                    lots,
                },
            }),
        { now, runs: true },
    );
    const copy = page.getByRole("button", { name: "Teklifi kopyala (lot)" });
    await expect(copy).toBeVisible();
    const warning = page.getByText(
        "EPİAŞ'ta şirketin o günkü saatlik teklifinin yerine geçer.",
    );
    const grid = page.getByRole("link", { name: "Şebeke seviyesi girilmedi" });
    const minimum = page.getByText("GÖP · En düşük fiyat 273,62 TL/MWh");
    const prices = page.getByText(
        "Fiyat sütunları (TL/MWh): 0 · 273,61 · 273,62 · 7.500",
    );
    await expect(prices).toBeVisible();
    await expect(grid).toHaveAttribute("href", /sales/);
    await expect(warning).toBeVisible();
    const button = (await copy.boundingBox())!;
    const note = (await warning.boundingBox())!;
    const upload = (await page
        .getByRole("button", { name: "GÖP Excel" })
        .boundingBox())!;
    const download = (await page
        .getByRole("button", { name: "Excel indir", exact: true })
        .boundingBox())!;
    expect(upload.y).toBeCloseTo(button.y, 0);
    expect(upload.x + upload.width).toBeCloseTo(download.x + download.width, 0);
    expect(note.x).toBeCloseTo(button.x, 0);
    expect(note.y).toBeGreaterThanOrEqual(button.y + button.height);
    const price = (await minimum.boundingBox())!;
    const link = (await grid.boundingBox())!;
    expect(link.x).toBeGreaterThan(price.x);
    expect(link.y).toBeLessThan(price.y + price.height);
    await expect(
        page.getByRole("rowheader", { name: "Teklif (lot)" }),
    ).toBeVisible();
    await page.setViewportSize({ width: 390, height: 844 });
    await expect(
        page.getByRole("columnheader", { name: "Teklif (lot)" }),
    ).toBeVisible();
    await expect(page.getByRole("row", { name: /09:00/ })).toContainText("-5");
    await copyButton(page).click();
    expect(
        (await page.evaluate(() => navigator.clipboard.readText())).split(
            "\n",
        )[9],
    ).toBe("0,520");
    await copy.click();
    expect(await page.evaluate(() => navigator.clipboard.readText())).toBe(
        lots.map((row) => row.join("\t")).join("\n"),
    );
    await expect(page.getByText("Teklif kopyalandı.")).toBeVisible();
    await expect(prices).toBeVisible();
    await expect(page.getByText(/273,61 · 273,62/)).toHaveCount(1);
    await page.clock.fastForward(31 * 60_000);
    await expect(copy).toHaveCount(0);
});

test("a shared day-ahead sale can only be copied", async ({ page }) => {
    const now = at(TODAY, 12);
    await openDay(
        page,
        TOMORROW,
        () =>
            forecastDay(TOMORROW, now, [1], {
                offer: {
                    minimum: 0,
                    levels: [0, 7500],
                    lots: Array.from({ length: 24 }, (_, hour) =>
                        hour === FIRST_HOUR ? [-10, -10] : [0, 0],
                    ),
                    upload: false,
                    grid_unknown: false,
                },
            }),
        { now },
    );
    await expect(
        page.getByRole("button", { name: "Teklifi kopyala (lot)" }),
    ).toBeVisible();
    await expect(page.getByRole("button", { name: "GÖP Excel" })).toHaveCount(
        0,
    );
    await expect(
        page.getByText(/yerine geçer|Şebeke seviyesi girilmedi/),
    ).toHaveCount(0);
});

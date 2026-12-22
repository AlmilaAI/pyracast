import type { Locator } from "@playwright/test";
import { expect, test, type Page } from "./support/test";
import {
    mockApi,
    paged,
    region,
    sessionIdentity,
    tenantRow,
} from "./support/workspace";
import { messages } from "../src/i18n/messages";
import { plantPath, publishedForecast } from "./support/forecast-series";

const fetches = [
    {
        forecast_id: 12,
        fetched_at: "2026-11-10T06:57:00Z",
        slot_at: "2026-11-10T06:50:00Z",
        energy: 11.25,
    },
    {
        forecast_id: 11,
        fetched_at: "2026-11-10T05:57:00Z",
        slot_at: "2026-11-10T05:50:00Z",
        energy: 12.5,
    },
];
const today = "2026-11-12";
const PLANT_TIMES = new Map([
    ["2026-11-10T06:50:00Z", "10 Nov, 09:50"],
    ["2026-11-10T05:50:00Z", "10 Nov, 08:50"],
    ["2026-11-10T06:57:00Z", "10 Nov, 09:57"],
    ["2026-11-10T05:57:00Z", "10 Nov, 08:57"],
]);
const plantTime = (value: string) => PLANT_TIMES.get(value) ?? value;
const SHOWN_DAYS = new Map([
    ["2026-11-11", "Yesterday, Wednesday 11 November"],
    ["2026-11-12", "Today, Thursday 12 November"],
]);

function answer(url: URL) {
    const date = url.searchParams.get("date");
    const best = url.searchParams.get("selection_mode") === "best";
    const chosen =
        Number(url.searchParams.get("forecast_id")) || (best ? 12 : undefined);
    const latest = date! >= today;
    const shown = fetches.find(
        (fetch) => fetch.forecast_id === (chosen ?? (latest ? 12 : 11)),
    );
    if (!shown)
        return {
            status: 400,
            json: {
                code: "invalid_request",
                message: "Check the highlighted values and try again.",
                fields: {
                    forecast_id: "Choose one of this day's forecast times.",
                },
            },
        };
    return {
        json: {
            date,
            timezone: region.timezone,
            freshness: latest ? "fresh" : "archived",
            selection: {
                mode: best ? "best" : chosen ? "manual" : "auto",
                rule:
                    chosen && !best
                        ? null
                        : latest
                          ? "latest"
                          : "closest_to_production",
                forecast_id: shown.forecast_id,
                options: fetches.map(
                    ({ forecast_id, fetched_at, slot_at }) => ({
                        forecast_id,
                        fetched_at,
                        slot_at,
                    }),
                ),
            },
            issue: {
                slot_at: shown.slot_at,
                issued_at: shown.fetched_at,
            },
            result: {
                complete: true,
                energy_mwh: shown.energy,
                coverage_fraction: 1,
                intervals: [],
                quality_flags: [],
            },
        },
    };
}

async function openForecast(page: Page, date: string) {
    await page.clock.setFixedTime(new Date("2026-11-12T12:00:00Z"));
    await mockApi(page);
    const requests: URL[] = [];
    await page.route(
        (url) =>
            url.pathname.startsWith("/api/") &&
            url.pathname.endsWith("/forecast/"),
        (route) => {
            const url = new URL(route.request().url());
            requests.push(url);
            return route.fulfill(answer(url));
        },
    );
    await page.goto("/app/");
    await page
        .getByRole("button", { name: /East array|Antalya solar park/ })
        .click();
    await page.getByLabel("Day", { exact: true }).fill(date);
    const panel = page.locator("section.panel");
    await expect(
        panel.getByText(SHOWN_DAYS.get(date) ?? date, { exact: true }),
    ).toBeVisible();
    return {
        requests,
        last: () => requests.at(-1)!,
        controls: page.locator(".forecast-controls"),
        times: page.getByLabel("Forecast time"),
        panel,
    };
}

async function showsAutomatic(controls: Locator, times: Locator) {
    await expect(times).toHaveValue("");
    await expect(times.locator("option:checked")).toHaveText("Automatic");
    await expect(controls.locator(".tag")).toHaveCount(0);
    await expect(
        controls.getByRole("button", { name: "Back to automatic" }),
    ).toHaveCount(0);
}

test("a past day opens in Automatic and a chosen update time survives reload", async ({
    page,
}) => {
    const { last, controls, times, panel } = await openForecast(
        page,
        "2026-11-11",
    );
    const total = panel.locator(".day-total strong");
    await expect(times.locator("option")).toHaveText([
        "Automatic",
        "Best forecast",
        plantTime(fetches[0]!.slot_at),
        plantTime(fetches[1]!.slot_at),
    ]);
    await showsAutomatic(controls, times);
    await expect(total).toHaveText("12.50 MWh");
    await expect(panel.getByText(/^Prepared /)).toHaveText(
        `Prepared ${plantTime(fetches[1]!.fetched_at)}`,
    );

    await times.selectOption("12");
    await expect.poll(() => last().searchParams.get("forecast_id")).toBe("12");
    await expect(controls.getByText("Manual", { exact: true })).toHaveCount(0);
    await expect(page).toHaveURL(/forecast=12/);
    await expect(times).toHaveValue("12");
    await expect(total).toHaveText("11.25 MWh");
    await expect(panel.getByText(/^Prepared /)).toHaveText(
        `Prepared ${plantTime(fetches[0]!.fetched_at)}`,
    );
    await expect(page.locator("section.panel .tag")).toHaveCount(0);

    await page.reload();
    await expect(times).toHaveValue("12");
    await expect(total).toHaveText("11.25 MWh");
    await times.focus();
    await times.selectOption("");
    await showsAutomatic(controls, times);
    await expect(times).toBeFocused();
    await expect(total).toHaveText("12.50 MWh");
});

test("today and tomorrow offer no older forecast and forget a remembered one", async ({
    page,
}) => {
    const { requests, times, panel } = await openForecast(page, today);
    await expect(panel.getByText(/^Prepared /)).toHaveText(
        `Prepared ${plantTime(fetches[0]!.fetched_at)}`,
    );
    await expect(times).toHaveCount(0);

    for (const date of [today, "2026-11-13"]) {
        await page.goto(`${plantPath}/forecast/?date=${date}&forecast=11`);
        await expect(panel.locator(".day-total strong")).toHaveText(
            "11.25 MWh",
        );
        await expect(page).toHaveURL(
            (url) => !url.searchParams.has("forecast"),
        );
        await expect(times).toHaveCount(0);
    }
    expect(requests.some((url) => url.searchParams.has("forecast_id"))).toBe(
        false,
    );
});

test("the best forecast is asked for on past days and forgotten on today", async ({
    page,
}) => {
    const { requests, last, controls, times, panel } = await openForecast(
        page,
        "2026-11-11",
    );
    const total = panel.locator(".day-total strong");
    await times.selectOption("best");
    await expect
        .poll(() => last().searchParams.get("selection_mode"))
        .toBe("best");
    expect(last().searchParams.has("forecast_id")).toBe(false);
    await expect(times.locator("option:checked")).toHaveText("Best forecast");
    await expect(page).toHaveURL(/forecast=best/);
    await page.reload();
    await expect(times).toHaveValue("best");
    await expect(total).toHaveText("11.25 MWh");
    await expect(panel.getByText(/^Prepared /)).toHaveText(
        `Prepared ${plantTime(fetches[0]!.fetched_at)}`,
    );
    await expect(controls.locator(".tag")).toHaveCount(0);
    await expect(
        controls.getByRole("button", { name: "Back to automatic" }),
    ).toHaveCount(0);

    await page.getByLabel("Day", { exact: true }).fill("2026-11-10");
    await expect.poll(() => last().searchParams.get("date")).toBe("2026-11-10");
    expect(last().searchParams.get("selection_mode")).toBe("best");
    await expect(times).toHaveValue("best");

    await page.getByLabel("Day", { exact: true }).fill(today);
    await expect.poll(() => last().searchParams.get("date")).toBe(today);
    await expect(times).toHaveCount(0);
    await expect(page).toHaveURL((url) => !url.searchParams.has("forecast"));
    const askedBest = requests.filter(
        (url) =>
            url.searchParams.get("date") === today &&
            url.searchParams.has("selection_mode"),
    );
    expect(askedBest).toEqual([]);
});

test("the downloads of Automatic and the best forecast are named by the time of each", async ({
    page,
}) => {
    const { times, panel } = await openForecast(page, "2026-11-11");
    const download = async () => {
        const file = page.waitForEvent("download");
        await panel.getByRole("button", { name: "Download Excel" }).click();
        return (await file).suggestedFilename();
    };
    const shown = panel.getByText(/^Prepared /);

    await expect(shown).toHaveText("Prepared 10 Nov, 08:57");
    expect(await download()).toBe(
        "pyracast-w1-sunfield-energy-p11-east-array-2026-11-11-20261110T0850-generation.xlsx",
    );
    await times.selectOption("best");
    await expect(shown).toHaveText("Prepared 10 Nov, 09:57");
    expect(await download()).toBe(
        "pyracast-w1-sunfield-energy-p11-east-array-2026-11-11-20261110T0950-generation.xlsx",
    );
});

test("a refused forecast time returns the published forecast and picker to Automatic", async ({
    page,
}) => {
    const forecast = await openForecast(page, "2026-11-11");
    const figure = forecast.panel.locator(".day-total strong");
    await expect(figure).toHaveText("12.50 MWh");
    const attempts: (string | null)[] = [];
    let release!: () => void;
    const gate = new Promise<void>((resolve) => {
        release = resolve;
    });
    await page.route("**/plants/21/forecast/**", async (route) => {
        const choice = new URL(route.request().url()).searchParams.get(
            "forecast_id",
        );
        attempts.push(choice);
        if (choice)
            return route.fulfill({
                status: 400,
                json: {
                    code: "invalid_request",
                    message: "Check the highlighted values and try again.",
                    fields: {
                        forecast_id: "Choose one of this day's forecast times.",
                    },
                },
            });
        await gate;
        return route.fulfill({ json: publishedForecast(60) });
    });
    try {
        await forecast.times.selectOption("12");
        await expect.poll(() => attempts).toEqual(["12", null]);
        await expect(figure).toHaveCount(0);
        await expect(forecast.panel.getByText("12.50 MWh")).toHaveCount(0);
        await expect(forecast.panel.getByRole("status")).toHaveText(
            "Loading generation forecast…",
        );
    } finally {
        release();
    }
    await expect(figure).toHaveText("12.00 MWh");
    expect(attempts).toEqual(["12", null]);
    await expect(forecast.times).toHaveCount(0);
    await expect
        .poll(() => new URL(page.url()).searchParams.has("forecast"))
        .toBe(false);
});

test("another validation error keeps the chosen forecast time and the automatic answer", async ({
    page,
}) => {
    const { requests, times, panel } = await openForecast(page, "2026-11-11");
    const automaticReads = requests.length;
    const message = "Choose a different forecast date.";
    await page.route("**/plants/21/forecast/**", (route) =>
        new URL(route.request().url()).searchParams.has("forecast_id")
            ? route.fulfill({
                  status: 400,
                  json: {
                      code: "invalid_request",
                      message,
                      fields: { date: message },
                  },
              })
            : route.fallback(),
    );
    await times.selectOption("12");
    await expect(panel.getByRole("alert")).toContainText(message);
    await expect(times).toHaveValue("12");
    await times.selectOption("");
    await expect(panel.locator(".day-total strong")).toHaveText("12.50 MWh");
    expect(requests).toHaveLength(automaticReads);
});

test("leaving the date returns the forecast time to Automatic", async ({
    page,
}) => {
    const { requests, last, controls, times } = await openForecast(
        page,
        "2026-11-11",
    );
    await times.selectOption("12");
    await expect.poll(() => last().searchParams.get("forecast_id")).toBe("12");
    await page.getByLabel("Day", { exact: true }).fill("2026-11-10");
    await expect.poll(() => last().searchParams.get("date")).toBe("2026-11-10");
    expect(last().searchParams.has("forecast_id")).toBe(false);
    await showsAutomatic(controls, times);

    const returned = requests.length;
    await page.getByLabel("Day", { exact: true }).fill("2026-11-11");
    await expect(page.locator("section.panel")).toContainText(
        "Yesterday, Wednesday 11 November",
    );
    await showsAutomatic(controls, times);
    expect(
        requests
            .slice(returned)
            .map((url) => url.searchParams.get("forecast_id")),
    ).not.toContain("12");
});

test("a day with one offered forecast clears an explicit choice", async ({
    page,
}) => {
    await mockApi(page);
    await page.route("**/plants/21/forecast/**", (route) =>
        route.fulfill({ json: publishedForecast(60) }),
    );
    await page.goto("/app/w/1/plants/11/forecast/?date=2026-11-11&forecast=1");
    await expect(page.getByText(/^Prepared /)).toBeVisible();
    await expect(page.getByLabel("Forecast time")).toHaveCount(0);
    await expect
        .poll(() => new URL(page.url()).searchParams.has("forecast"))
        .toBe(false);
});

for (const language of ["en", "tr"] as const) {
    for (const role of ["admin", "viewer"] as const) {
        test(`forecast choices and update times follow the plant clock for ${role} in ${language}`, async ({
            page,
        }) => {
            await page.setViewportSize({ width: 390, height: 844 });
            await page.clock.setFixedTime(new Date("2026-11-10T21:01:00Z"));
            const account = await mockApi(page);
            await page.route("**/api/session/", (route) =>
                route.fulfill({
                    json: { ...sessionIdentity(account.current), language },
                }),
            );
            await page.route("**/api/tenants/", (route) =>
                route.fulfill({
                    json: paged([
                        tenantRow({ id: 1, name: "Sunfield Energy", role }),
                    ]),
                }),
            );
            const date = "2026-11-10";
            const url = `${plantPath}/forecast/?date=${date}`;
            await page.route("**/plants/21/forecast/**", (route) => {
                const request = new URL(route.request().url());
                if (request.searchParams.get("date") !== date)
                    return route.fulfill({ json: publishedForecast(60) });
                const response = answer(request);
                return route.fulfill({
                    ...response,
                    json: { ...response.json, timezone: "UTC" },
                });
            });
            const words = messages[language].DataSource;
            await page.goto(url);
            const select = page.getByLabel(words.forecast_time);
            await expect(select.locator("option")).toHaveText([
                words.automatic,
                words.best,
                /09:50$/,
                /08:50$/,
            ]);
            const panel = page.locator("section.panel");
            const line = panel.getByText(
                language === "tr" ? /^Hazırlandı / : /^Prepared /,
            );
            await expect.soft(line).toHaveText(/08:57$/);
            await expect(
                page.getByText(language === "tr" ? "Manuel" : "Manual", {
                    exact: true,
                }),
            ).toHaveCount(0);
            await expect(
                page.getByRole("button", {
                    name:
                        language === "tr"
                            ? "Otomatiğe dön"
                            : "Back to automatic",
                }),
            ).toHaveCount(0);
            const download = page.waitForEvent("download");
            await panel
                .getByRole("button", {
                    name: language === "tr" ? "Excel indir" : "Download Excel",
                })
                .click();
            expect((await download).suggestedFilename()).toContain("T0850");
            for (const choice of ["11", "best"]) {
                await select.selectOption(choice);
                await expect(page).toHaveURL(new RegExp(`forecast=${choice}$`));
                await page.reload();
                await expect(select).toHaveValue(choice);
            }
            await page.goto(
                `${plantPath}/forecast/?date=2026-11-09&forecast=1`,
            );
            await expect(page).toHaveURL(/date=2026-11-09$/);
            await expect(select).toHaveCount(0);
        });
    }
}

for (const choice of ["best", "12"]) {
    test(`a refused ${choice === "best" ? "Best" : "damaged"} forecast leaves a way to Automatic`, async ({
        page,
    }) => {
        await page.clock.setFixedTime(new Date("2026-11-12T12:00:00Z"));
        await mockApi(page);
        await page.route("**/plants/21/forecast/**", (route) => {
            const url = new URL(route.request().url());
            if (url.searchParams.has("selection_mode"))
                return route.fulfill({
                    status: 400,
                    json: {
                        code: "invalid_request",
                        message: "Check the highlighted values and try again.",
                        fields: {
                            selection_mode:
                                "Choose one of this day's forecasts.",
                        },
                    },
                });
            if (url.searchParams.has("forecast_id"))
                return route.fulfill({
                    status: 400,
                    json: {
                        code: "calculation_out_of_range",
                        message: "The forecast could not be calculated.",
                    },
                });
            return route.fulfill(answer(url));
        });
        await page.goto(
            `${plantPath}/forecast/?date=2026-11-11&forecast=${choice}`,
        );
        const select = page.getByLabel("Forecast time");
        await expect(select.locator("option").first()).toHaveText("Automatic");
        if (choice === "12") {
            await expect(
                page.getByRole("alert").filter({
                    hasText: "The forecast could not be calculated.",
                }),
            ).toBeVisible();
            await expect(select).toHaveValue(choice);
            await select.selectOption("");
        }
        await expect(page).toHaveURL(/date=2026-11-11$/);
        await expect(select).toHaveValue("");
        await expect(
            page.locator("section.panel .day-total strong"),
        ).toHaveText("12.50 MWh");
    });
}

for (const returnToRefused of [false, true]) {
    test(
        returnToRefused
            ? "a refusal clears the displayed time after navigation returns to it"
            : "a late refusal leaves the newer pending forecast in the address",
        async ({ page }) => {
            await page.clock.setFixedTime(new Date("2026-11-12T12:00:00Z"));
            await mockApi(page);
            const earlierRead = Promise.withResolvers<void>();
            const releaseRefusal = Promise.withResolvers<void>();
            const newerNavigation = Promise.withResolvers<void>();
            const releaseNavigation = Promise.withResolvers<void>();
            const unexpected: string[] = [];
            const message = "Choose one of this day's forecast times.";
            await page.route(
                (url) =>
                    url.pathname.endsWith("/forecast/") &&
                    url.searchParams.has("_rsc"),
                async (route) => {
                    const url = new URL(route.request().url());
                    if (url.searchParams.get("forecast") === "11") {
                        newerNavigation.resolve();
                        await releaseNavigation.promise;
                    } else if (
                        !returnToRefused &&
                        !url.searchParams.has("forecast")
                    ) {
                        unexpected.push(url.search);
                        await releaseNavigation.promise;
                    }
                    return route.fallback();
                },
            );
            await page.route("**/plants/21/forecast/**", async (route) => {
                const url = new URL(route.request().url());
                if (url.searchParams.get("forecast_id") === "12") {
                    earlierRead.resolve();
                    await releaseRefusal.promise;
                    return route.fulfill({
                        status: 400,
                        json: {
                            code: "invalid_request",
                            message,
                            fields: { forecast_id: message },
                        },
                    });
                }
                return route.fulfill(answer(url));
            });
            await page.goto(`${plantPath}/forecast/?date=2026-11-11`);
            const time = page.getByLabel("Forecast time", { exact: true });
            try {
                await time.selectOption("12");
                await earlierRead.promise;
                await time.selectOption("11");
                await newerNavigation.promise;
                await expect(
                    page.getByRole("navigation", { name: "Plant sections" }),
                ).toHaveAttribute("aria-busy", "true");
                await expect(page).toHaveURL(/forecast=12$/);
                releaseRefusal.resolve();
                await expect(
                    page.getByRole("alert").filter({ hasText: message }),
                ).toBeVisible();
                if (returnToRefused) {
                    await expect(page).toHaveURL(/forecast=12$/);
                    await time.selectOption("12");
                }
            } finally {
                releaseRefusal.resolve();
                releaseNavigation.resolve();
            }
            await expect(page).toHaveURL(
                returnToRefused ? /date=2026-11-11$/ : /forecast=11$/,
            );
            await expect(time).toHaveValue(returnToRefused ? "" : "11");
            await expect(
                page.locator("section.panel .day-total strong"),
            ).toHaveText("12.50 MWh");
            expect(unexpected).toEqual([]);
        },
    );
}

test("neither language names a data source the screen no longer offers", () => {
    const texts = JSON.stringify(messages).toLocaleLowerCase("tr");
    for (const retired of [
        "before sunrise",
        "calculated from satellite",
        "doğumu öncesi",
        "verisinden hesaplanan",
    ])
        expect(texts).not.toContain(retired);
});

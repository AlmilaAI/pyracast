import { readFile, readdir } from "node:fs/promises";
import { messages } from "../src/i18n/messages";
import {
    methodComparison,
    methodDate,
    mockPublishedForecast,
    plantPath,
    publishedForecast,
} from "./support/forecast-series";
import { expect, test } from "./support/test";
import { paged, region, tenantRow } from "./support/workspace";

const forecastPath = `${plantPath}/forecast/`;
const comparisonPath = `${plantPath}/production/?view=comparison`;

for (const role of ["admin", "viewer"] as const) {
    test(`plant sections omit calibration for a workspace ${role} on a phone`, async ({
        page,
    }) => {
        await page.setViewportSize({ width: 390, height: 844 });
        await mockPublishedForecast(page, "en");
        await page.route("**/plants/21/outages/", (route) =>
            route.fulfill({ json: paged([]) }),
        );
        await page.route("**/api/tenants/", (route) =>
            route.fulfill({
                json: paged([
                    tenantRow({ id: 1, name: "Sunfield Energy", role }),
                ]),
            }),
        );
        const requests: string[] = [];
        page.on("request", (request) => {
            const path = new URL(request.url()).pathname;
            if (/\/calibrations?\//.test(path)) requests.push(path);
        });
        const words = messages.en.PlantWorkspace;
        const sections = [
            "forecast",
            "production",
            "outages",
            "settings",
        ] as const;
        const tabs = page.getByRole("navigation", {
            name: words.plantSections,
        });
        for (const section of sections) {
            const response = await page.goto(`${plantPath}/${section}/`);
            expect(response?.status()).toBe(200);
            await expect(
                tabs.getByRole("button", { name: words[section], exact: true }),
            ).toHaveAttribute("aria-current", "page");
            expect
                .soft(await tabs.getByRole("button").allTextContents())
                .toEqual(sections.map((name) => words[name]));
        }
        expect(requests).toEqual([]);
    });
}

test("the slashless calibration address redirects to Forecast with the selected date", async ({
    request,
}) => {
    const response = await request.get(
        `${plantPath}/calibration?date=2026-12-01`,
        {
            maxRedirects: 0,
        },
    );
    expect(response.status()).toBe(307);
    expect(response.headers().location).toBe(`${forecastPath}?date=2026-12-01`);
});

test("the former calibration address opens Forecast with the selected date", async ({
    page,
}) => {
    await mockPublishedForecast(page, "en");
    const address = `${plantPath}/calibration/?date=2026-12-01`;
    const target = `${forecastPath}?date=2026-12-01`;
    const response = await page.request.get(address, { maxRedirects: 0 });
    expect(response.status()).toBe(307);
    expect(response.headers().location).toBe(target);
    await page.goto(address);
    await expect(page).toHaveURL((url) => url.pathname + url.search === target);
    await expect(
        page
            .getByRole("navigation", {
                name: messages.en.PlantWorkspace.plantSections,
            })
            .getByRole("button", { name: "Forecast", exact: true }),
    ).toHaveAttribute("aria-current", "page");
});

test("automatic forecast and comparison reads omit source and time parameters", async ({
    page,
}) => {
    const forecastReads = await mockPublishedForecast(page, "en");
    await page.route("**/plants/21/performance/**", (route) =>
        route.fulfill({ json: methodComparison() }),
    );
    await page.route("**/regions/11/forecast/**", (route) =>
        route.fulfill({
            json: { date: methodDate, timezone: region.timezone, result: null },
        }),
    );
    const urls: URL[] = [];
    page.on("request", (request) => {
        const url = new URL(request.url());
        if (url.pathname.startsWith("/api/")) urls.push(url);
    });
    await page.goto(`${forecastPath}?date=${methodDate}&resolution_minutes=30`);
    for (const date of [methodDate, "2026-11-10", "2026-11-09"]) {
        await page.getByLabel("Day", { exact: true }).fill(date);
        await expect
            .poll(() =>
                urls.some(
                    (url) =>
                        url.pathname.endsWith("/plants/21/forecast/") &&
                        url.searchParams.get("date") === date &&
                        url.searchParams.get("resolution_minutes") === null,
                ),
            )
            .toBe(true);
    }
    await page.goto(`${forecastPath}?date=${methodDate}&view=irradiance`);
    await expect(
        page.locator("section.panel h2, section.panel .empty"),
    ).toBeVisible();
    expect(
        new Set(forecastReads.map((query) => query.get("resolution_minutes"))),
    ).toEqual(new Set([null]));
    await page.goto(comparisonPath);
    await expect(page.getByRole("table").first()).toBeVisible();
    expect(
        urls.find((url) => url.pathname.endsWith("/performance/"))?.search,
    ).toBe("");
    const range = page.waitForRequest(
        (request) =>
            request.url().includes("/performance/?") &&
            new URL(request.url()).searchParams.has("start_date"),
    );
    await page
        .getByLabel("Date range", { exact: true })
        .selectOption("last_week");
    const params = new URL((await range).url()).searchParams;
    expect(params.has("end_date")).toBe(true);
    expect(params.has("forecast_time")).toBe(false);
    for (const parameter of ["data_source", "forecast_id", "selection_mode"]) {
        expect
            .soft(
                urls
                    .filter((url) => url.searchParams.has(parameter))
                    .map(String),
                parameter,
            )
            .toEqual([]);
    }
    expect(
        urls
            .filter((url) => /\/regions\/\d+\/forecast\/$/.test(url.pathname))
            .map(String),
    ).toEqual([]);
});

test("an irradiance address opens generation and a date change drops the view", async ({
    page,
}) => {
    await mockPublishedForecast(page, "en");
    await page.route("**/regions/11/forecast/**", (route) =>
        route.fulfill({
            json: {
                date: methodDate,
                timezone: region.timezone,
                freshness: "fresh",
                result: {
                    complete: true,
                    energy_kwh_m2: 4,
                    intervals: [],
                },
            },
        }),
    );
    await page.goto(`${forecastPath}?view=irradiance&date=${methodDate}`);
    const date = page.getByLabel("Day", { exact: true });
    await expect(date).toHaveValue(methodDate);
    const panel = page.locator("section.panel");
    await expect(panel.getByRole("heading", { level: 2 })).toBeVisible();
    expect
        .soft(await panel.getByRole("heading", { level: 2 }).textContent())
        .toBe("Production forecast");
    expect
        .soft(
            await panel
                .getByRole("img", { name: "Hourly production (MWh)" })
                .count(),
        )
        .toBe(1);
    expect
        .soft(
            await page
                .getByRole("navigation", { name: "Forecast views" })
                .count(),
        )
        .toBe(0);
    const downloaded = page.waitForEvent("download");
    await page.getByRole("button", { name: "Download Excel" }).click();
    expect
        .soft((await downloaded).suggestedFilename())
        .toMatch(/-generation\.xlsx$/);
    await date.fill("2026-11-10");
    await expect(page).toHaveURL(/date=2026-11-10/);
    expect(new URL(page.url()).searchParams.has("view")).toBe(false);
});

for (const language of ["en", "tr"] as const) {
    const words = messages[language];
    const workspace = words.PlantWorkspace;
    for (const role of ["admin", "viewer"] as const) {
        test(`forecast controls, comparison and settings show only applicable choices for ${role} in ${language}`, async ({
            page,
        }) => {
            await page.setViewportSize({ width: 390, height: 844 });
            await mockPublishedForecast(page, language);
            await page.route("**/api/tenants/", (route) =>
                route.fulfill({
                    json: paged([
                        tenantRow({ id: 1, name: "Sunfield Energy", role }),
                    ]),
                }),
            );
            await page.route("**/plants/21/forecast/**", (route) => {
                const date = new URL(route.request().url()).searchParams.get(
                    "date",
                );
                return route.fulfill({
                    json: {
                        ...publishedForecast(60),
                        date,
                        selection:
                            date === methodDate
                                ? null
                                : {
                                      mode: "auto",
                                      forecast_id: 3,
                                      options: [
                                          {
                                              forecast_id: 3,
                                              fetched_at:
                                                  "2026-11-09T06:00:00Z",
                                          },
                                          {
                                              forecast_id: 2,
                                              fetched_at:
                                                  "2026-11-08T06:00:00Z",
                                          },
                                      ],
                                  },
                    },
                });
            });
            await page.route("**/plants/21/performance/**", (route) =>
                route.fulfill({ json: methodComparison() }),
            );
            await page.goto(`${forecastPath}?date=${methodDate}`);
            await expect(
                page.getByRole("heading", {
                    name: words.Forecast.electrical_generation,
                }),
            ).toBeVisible();
            const time = page.getByLabel(words.DataSource.forecast_time, {
                exact: true,
            });
            await expect(time).toHaveCount(0);
            const date = page.getByLabel(words.ProductionHistory.day, {
                exact: true,
            });
            await date.fill("2026-11-09");
            await expect(time).toBeVisible();
            const dateBox = await page
                .locator(".archive-date-nav")
                .boundingBox();
            const timeBox = await page.locator(".forecast-time").boundingBox();
            if (!dateBox || !timeBox) {
                throw new Error("Expected visible forecast fields");
            }
            await expect(
                page.getByLabel("Interval", { exact: true }),
            ).toHaveCount(0);
            await expect(
                page.getByLabel("Aralık", { exact: true }),
            ).toHaveCount(0);
            expect(dateBox.x).toBeGreaterThanOrEqual(0);
            expect(dateBox.x + dateBox.width).toBeLessThanOrEqual(390);
            expect(Math.abs(dateBox.width - timeBox.width)).toBeLessThanOrEqual(
                1,
            );
            expect(timeBox.y).toBeGreaterThanOrEqual(
                dateBox.y + dateBox.height,
            );
            expect
                .soft(await page.getByRole("radio").count(), "data options")
                .toBe(0);
            expect
                .soft(
                    await page
                        .getByRole("navigation", {
                            name:
                                language === "tr"
                                    ? "Tahmin görünümleri"
                                    : "Forecast views",
                        })
                        .count(),
                    "forecast views",
                )
                .toBe(0);
            await page.goto(comparisonPath);
            await expect(page.getByRole("table").first()).toBeVisible();
            expect
                .soft(
                    await page
                        .getByRole("button", {
                            name:
                                language === "tr"
                                    ? "Uydu verisi"
                                    : "Satellite data",
                        })
                        .count(),
                    "comparison source choices",
                )
                .toBe(0);
            await page.goto(`${plantPath}/settings/?view=configuration`);
            await expect(
                page.getByRole("heading", { name: workspace.technicalDetails }),
            ).toBeAttached();
            await expect(
                page.getByText(
                    language === "tr"
                        ? "Kaydettiğinizde sırada bekleyen veya hesaplanmakta olan kalibrasyon eskir."
                        : "Saving makes a queued or calculating calibration outdated.",
                    { exact: true },
                ),
            ).toHaveCount(0);
        });
    }
}

function retiredMessageKeys(value: unknown, path: string): string[] {
    if (typeof value === "string")
        return /satellite|uydu|calibrat|kalibrasyon/i.test(value) ? [path] : [];
    if (value && typeof value === "object")
        return Object.entries(value).flatMap(([key, child]) =>
            retiredMessageKeys(child, `${path}.${key}`),
        );
    return [];
}

test("customer messages and the offline page omit retired data wording", async () => {
    const findings: string[] = [];
    for (const language of ["en", "tr"]) {
        const directory = `messages/${language}`;
        for (const file of (await readdir(directory)).filter((file) =>
            file.endsWith(".json"),
        )) {
            const catalogue: unknown = JSON.parse(
                await readFile(`${directory}/${file}`, "utf8"),
            );
            findings.push(
                ...retiredMessageKeys(catalogue, `${language}/${file}`),
            );
        }
    }
    expect.soft(findings).toEqual([]);
    const worker = await readFile("public/app/sw.js", "utf8");
    expect(
        worker.match(
            /satellite|uydu|estimated actuals|gerçekleşen tahmin|provider|sağlayıcı/gi,
        ) ?? [],
    ).toEqual([]);
});

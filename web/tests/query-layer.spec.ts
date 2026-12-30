import { expect, test, type Page } from "./support/test";
import { mockApi, paged, plant, region, tenantRow } from "./support/workspace";
import { errorBody } from "./support/errors";

const FIVE_MINUTES = 5 * 60_000;

function forecast(energy: number) {
    return {
        date: "2026-11-20",
        timezone: region.timezone,
        freshness: "fresh",
        configuration_id: 31,
        issue: {
            slot_at: "2026-11-19T18:00:00Z",
            issued_at: "2026-11-19T18:10:00Z",
        },
        result: {
            complete: true,
            energy_mwh: energy,
            coverage_fraction: 1,
            quality_flags: [],
            intervals: [
                {
                    start: "2026-11-20T09:00:00Z",
                    end: "2026-11-20T10:00:00Z",
                    mean_power_mw: energy,
                    energy_mwh: energy,
                },
            ],
        },
    };
}

function countApiRequests(page: Page) {
    const counter = { value: 0 };
    page.on("request", (request) => {
        if (new URL(request.url()).pathname.startsWith("/api/"))
            counter.value++;
    });
    return counter;
}

async function openPlant(page: Page, section?: string) {
    await page.goto("/app/");
    await page.getByRole("link", { name: /East array/ }).click();
    if (section)
        await page.getByRole("button", { name: section, exact: true }).click();
}

const generation = (page: Page) =>
    page.locator(".day-total", { hasText: "Forecast" });

async function expectChart(page: Page) {
    await expect(generation(page)).toContainText("237.773\u00a0MWh");
    const columns = page
        .getByRole("img", { name: "Hourly production (MWh)", exact: true })
        .locator(".chart-column");
    await expect(columns).toHaveCount(1);
    await expect(columns.first()).toHaveAttribute("title", /237\.773\sMWh$/);
}

test("a failing second forecast poll keeps the chart on screen", async ({
    page,
}) => {
    await page.clock.install({ time: new Date("2026-11-19T12:00:00Z") });
    await mockApi(page);
    let fail = false;
    await page.route("**/plants/21/forecast/**", (route) =>
        fail
            ? route.fulfill({
                  status: 503,
                  json: errorBody("busy", "Forecast service is busy."),
              })
            : route.fulfill({ json: forecast(237.773) }),
    );
    await openPlant(page);
    await expectChart(page);
    fail = true;
    await page.clock.runFor(120_000);
    await expect(
        page.locator("main").getByRole("alert").filter({
            hasText: "Could not refresh",
        }),
    ).toContainText("Forecast service is busy.");
    await expectChart(page);
    fail = false;
    await page.getByRole("button", { name: "Try again", exact: true }).click();
    await expect(
        page.locator("main").getByRole("alert").filter({
            hasText: "Could not refresh",
        }),
    ).toHaveCount(0);
    await expectChart(page);
});

test("a hidden tab makes no request", async ({ page }) => {
    await page.clock.install({ time: new Date("2026-11-19T12:00:00Z") });
    await mockApi(page);
    await page.route("**/plants/21/forecast/**", (route) =>
        route.fulfill({ json: forecast(12) }),
    );
    await openPlant(page);
    await expect(generation(page)).toContainText("12");
    await page.evaluate(() => {
        Object.defineProperty(document, "visibilityState", {
            configurable: true,
            value: "hidden",
        });
        document.dispatchEvent(new Event("visibilitychange"));
    });
    const requests = countApiRequests(page);
    await page.clock.runFor(FIVE_MINUTES);
    expect(requests.value).toBe(0);
});

for (const screen of [
    { name: "portfolio" },
    { name: "plant forecast", section: "Forecast" },
    { name: "plant production as a member", section: "Production" },
    { name: "plant settings", section: "Settings" },
    { name: "inbox", inbox: true },
] as const) {
    test(`the ${screen.name} screen makes at most 25 API requests in five visible minutes`, async ({
        page,
    }) => {
        await page.clock.install({ time: new Date("2026-11-19T12:00:00Z") });
        await mockApi(page);
        if (screen.name === "plant production as a member")
            await page.route("**/api/tenants/", (route) =>
                route.fulfill({
                    json: paged([
                        tenantRow({
                            id: 1,
                            name: "Sunfield Energy",
                            role: "viewer",
                        }),
                    ]),
                }),
            );
        const requests = countApiRequests(page);
        if ("inbox" in screen) {
            await page.goto("/app/");
            await page.getByRole("button", { name: "Change requests" }).click();
        } else if ("section" in screen) {
            await openPlant(page, screen.section);
            if (screen.name === "plant settings")
                await page
                    .getByRole("button", {
                        name: "Forecast email",
                        exact: true,
                    })
                    .click();
        } else await page.goto("/app/");
        await expect(page.locator("main h1").first()).toBeVisible();
        await page.clock.runFor(FIVE_MINUTES);
        expect(requests.value).toBeLessThanOrEqual(25);
    });
}

test("a portfolio of 101 plants over three pages keeps the request budget while it polls", async ({
    page,
}) => {
    await page.clock.install({ time: new Date("2026-11-19T12:00:00Z") });
    await mockApi(page);
    const sites = Array.from({ length: 101 }, (_, index) =>
        index === 0
            ? { ...region, plant }
            : {
                  ...region,
                  id: 100 + index,
                  name: `Site ${index}`,
                  plant: { ...plant, id: 1000 + index, name: `Array ${index}` },
              },
    );
    let siteReads = 0;
    let polled = () => {};
    const pollRead = new Promise<void>((resolve) => (polled = resolve));
    await page.route(
        (url) => url.pathname === "/api/tenants/1/sites/",
        (route) => {
            if (++siteReads === 6) polled();
            const number = Number(
                new URL(route.request().url()).searchParams.get("page") ?? "1",
            );
            return route.fulfill({
                json: {
                    count: sites.length,
                    next:
                        number < 3
                            ? `/api/tenants/1/sites/?page=${number + 1}`
                            : null,
                    previous: null,
                    results: sites.slice((number - 1) * 50, number * 50),
                },
            });
        },
    );
    const requests = countApiRequests(page);
    let forecastReads = 0;
    await page.route("**/api/**/forecast/?**", (route) => {
        forecastReads++;
        return route.fallback();
    });
    const tomorrow = page.getByText("No forecast for tomorrow.");
    await page.goto("/app/");
    await expect(page.getByRole("link", { name: /Array 100/ })).toBeVisible();
    await expect(page.locator(".plant-row")).toHaveCount(101);
    expect(siteReads).toBe(3);
    await expect(tomorrow).toHaveCount(20);
    expect(forecastReads).toBe(20);
    await page.clock.runFor(60_000);
    expect(siteReads).toBe(3);
    await page.clock.runFor(30_000);
    await pollRead;
    await expect(tomorrow).toHaveCount(40);
    expect(siteReads).toBe(6);
    expect(forecastReads).toBeLessThanOrEqual(40);
    expect(requests.value - forecastReads).toBeLessThanOrEqual(25);
});

import { expect, test } from "./support/test";
import { mockApi, region } from "./support/workspace";
import type { Page } from "@playwright/test";

function forecastRead(page: Page, id?: string | null) {
    return page.waitForResponse((response) => {
        const url = new URL(response.url());
        return (
            url.pathname ===
                `/api/tenants/1/regions/${region.id}/plants/21/forecast/` &&
            url.searchParams.get("date") === "2026-11-14" &&
            (id === undefined || url.searchParams.get("forecast_id") === id)
        );
    });
}

// Advances exactly one poll period and waits for the answer of that single poll.
async function pollOnce(page: Page) {
    const polled = forecastRead(page);
    await page.clock.runFor(30_000);
    return polled;
}

const savedAt = "2026-11-14T03:00:00Z";
const laterAt = "2026-11-14T09:00:00Z";
const methodAt = "2026-11-14T07:00:00Z";
const PLANT_TIMES = new Map([
    ["2026-11-14T03:00:00Z", "06:00"],
    ["2026-11-14T09:00:00Z", "12:00"],
    [methodAt, "10:00"],
]);
const NEXT_DAY_TIMES = new Map([
    ["2026-11-14T03:00:00Z", "14 Nov, 06:00"],
    ["2026-11-14T09:00:00Z", "14 Nov, 12:00"],
    [methodAt, "14 Nov, 10:00"],
]);
const plantTime = (value: string) => PLANT_TIMES.get(value) ?? value;
const nextDayTime = (value: string) => NEXT_DAY_TIMES.get(value) ?? value;

async function openToday(page: Page, start = "2026-11-14T20:59:40Z") {
    await page.clock.install({ time: new Date(start) });
    await page.clock.setFixedTime(start);
    await mockApi(page);
    const day = { ended: false, methodPublished: false };
    await page.route("**/plants/21/forecast/**", async (route) => {
        const url = new URL(route.request().url());
        expect(url.searchParams.has("data_source")).toBe(false);
        const date = url.searchParams.get("date");
        const chosen = Number(url.searchParams.get("forecast_id")) || null;
        const past = date === "2026-11-14" && day.ended;
        if (past && chosen === 2)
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
        const energy = past ? 230 : 237.773;
        const shownAt = past
            ? savedAt
            : day.methodPublished
              ? methodAt
              : laterAt;
        await route.fulfill({
            json: {
                date,
                timezone: region.timezone,
                freshness: past ? "archived" : "fresh",
                issue: {
                    slot_at: shownAt,
                    issued_at: past ? savedAt : laterAt,
                },
                selection: {
                    mode: chosen ? "manual" : "auto",
                    rule: chosen ? null : "latest",
                    forecast_id: past ? 1 : 2,
                    options: past
                        ? [{ forecast_id: 1, fetched_at: savedAt }]
                        : [
                              {
                                  forecast_id: 2,
                                  fetched_at: laterAt,
                                  slot_at: day.methodPublished
                                      ? methodAt
                                      : null,
                              },
                              { forecast_id: 1, fetched_at: savedAt },
                          ],
                },
                result: {
                    complete: true,
                    energy_mwh: energy,
                    coverage_fraction: 1,
                    quality_flags: [],
                    intervals: [
                        {
                            start: "2026-11-14T09:00:00Z",
                            end: "2026-11-14T10:00:00Z",
                            mean_power_mw: energy,
                            energy_mwh: energy,
                        },
                    ],
                },
            },
        });
    });
    await page.goto("/app/");
    await page
        .getByRole("button", { name: /East array|Antalya solar park/ })
        .click();
    const requested = forecastRead(page);
    await page.getByLabel("Forecast date").fill("2026-11-14");
    await requested;
    const panel = page.locator("section.panel");
    return {
        day,
        panel,
        generation: page.locator(".stat", { hasText: "Daily total" }),
        controls: page.locator(".forecast-controls"),
        times: page.getByLabel("Forecast time"),
        dataLine: panel.getByText(/^Forecast made at /),
    };
}

async function endTheDay(page: Page, day: { ended: boolean }) {
    await page.clock.setFixedTime("2026-11-14T21:00:00Z");
    day.ended = true;
    await pollOnce(page);
}

test("after midnight the day keeps a forecast saved before its sunrise", async ({
    page,
}) => {
    const { day, panel, generation, controls, times, dataLine } =
        await openToday(page);
    await expect(generation).toContainText("237.77 MWh");
    await expect(times).toHaveValue("");
    await expect(times.locator("option")).toHaveText([
        "Automatic",
        plantTime(laterAt),
        plantTime(savedAt),
    ]);
    await expect(controls.locator(".tag")).toHaveCount(0);
    await expect(dataLine).toHaveText(`Forecast made at ${plantTime(laterAt)}`);

    await endTheDay(page, day);
    await expect(dataLine).toHaveText(
        `Forecast made at ${nextDayTime(savedAt)}`,
    );
    await expect(times).toHaveCount(0);
    await expect(page.getByLabel("Forecast date")).toHaveValue("2026-11-14");
    await expect(generation).toContainText("230");
    await expect(
        panel.getByRole("heading", { name: "Production forecast" }),
    ).toBeVisible();
    await expect(panel.getByText(/^Satellite data: /)).toHaveCount(0);
    await expect(
        page.getByRole("table", { name: "Hourly values" }),
    ).toBeVisible();
});

test("a publication that reuses the chosen id at another time returns to Automatic", async ({
    page,
}) => {
    const { day, times, dataLine } = await openToday(
        page,
        "2026-11-14T19:00:00Z",
    );
    const chosen = forecastRead(page);
    await times.selectOption("2");
    expect(new URL((await chosen).url()).searchParams.get("forecast_id")).toBe(
        "2",
    );
    await expect(times).toHaveValue("2");
    await expect(times.locator("option:checked")).toHaveText(
        plantTime(laterAt),
    );
    await expect(dataLine).toHaveText(`Forecast made at ${plantTime(laterAt)}`);

    const methodDataLine = `Forecast made at ${plantTime(methodAt)}`;
    const display = await page.evaluateHandle((line) => {
        const observed = { showedOtherTimeForChoice: false };
        const observer = new MutationObserver(() => {
            if (
                document.querySelector<HTMLSelectElement>(
                    ".forecast-controls select:has(option[value='2'])",
                )?.value === "2" &&
                document
                    .querySelector("section.panel")
                    ?.textContent?.includes(line)
            )
                observed.showedOtherTimeForChoice = true;
        });
        observer.observe(document.body, {
            attributes: true,
            childList: true,
            characterData: true,
            subtree: true,
        });
        return observed;
    }, methodDataLine);

    day.methodPublished = true;
    const automatic = forecastRead(page, null);
    const polled = await pollOnce(page);
    expect(new URL(polled.url()).searchParams.get("forecast_id")).toBe("2");
    expect(polled.status()).toBe(200);

    await expect(times).toHaveValue("");
    await expect(times.locator("option:checked")).toHaveText("Automatic");
    await expect(page).toHaveURL(/date=2026-11-14$/);
    await expect(dataLine).toHaveText(methodDataLine);
    expect((await automatic).status()).toBe(200);
    const next = new URL((await pollOnce(page)).url());
    expect(next.searchParams.get("resolution_minutes")).toBeNull();
    expect(next.searchParams.has("forecast_id")).toBe(false);
    await expect(dataLine).toHaveText(methodDataLine);
    await expect(times).toHaveValue("");
    expect(await display.jsonValue()).toEqual({
        showedOtherTimeForChoice: false,
    });
});

test("a time chosen today that is refused after midnight shows the automatic forecast", async ({
    page,
}) => {
    const { day, panel, generation, controls, times, dataLine } =
        await openToday(page);
    const chosen = forecastRead(page);
    await times.selectOption("2");
    await chosen;
    await expect(times).toHaveValue("2");
    await expect(times.locator("option:checked")).toHaveText(
        plantTime(laterAt),
    );
    await expect(page).toHaveURL(/forecast=2/);
    await expect(generation).toContainText("237.77 MWh");

    await endTheDay(page, day);
    await expect(generation).toContainText("230");
    await expect(dataLine).toHaveText(
        `Forecast made at ${nextDayTime(savedAt)}`,
    );
    await expect(times).toHaveCount(0);
    await expect
        .poll(() => new URL(page.url()).searchParams.has("forecast"))
        .toBe(false);
    await expect(controls.locator(".tag")).toHaveCount(0);
    const next = new URL((await pollOnce(page)).url());
    expect(next.searchParams.get("resolution_minutes")).toBeNull();
    expect(next.searchParams.has("forecast_id")).toBe(false);
    await expect(times).toHaveCount(0);
    await expect(panel).not.toContainText("237.77");
    await expect(
        page.getByRole("table", { name: "Hourly values" }),
    ).not.toContainText("237.77");
});

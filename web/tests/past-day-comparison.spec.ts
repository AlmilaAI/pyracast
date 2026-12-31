import { accessibilityViolations } from "./support/accessibility";
import { errorBody } from "./support/errors";
import {
    comparisonHour,
    forecastIssue,
    hourlyComparison,
    methodDate,
    missingForecast,
    mockHourlyComparison,
    mockPublishedForecast,
    plantPath,
    publishedForecast,
    routeHourlyForecast,
} from "./support/forecast-series";
import { expect, test } from "./support/test";
import { answer, mockApi, region, sessionIdentity } from "./support/workspace";

const forecastPath = `${plantPath}/forecast/`;
const clockNow = new Date("2026-11-12T12:00:00Z");

function singleDayComparison(
    date: string,
    overrides: Partial<
        ReturnType<typeof hourlyComparison>["days"][number]
    > = {},
    topOverrides: Partial<ReturnType<typeof hourlyComparison>> = {},
) {
    const base = hourlyComparison();
    const baseDay = base.days.find((day) => day.date === methodDate)!;
    return {
        ...base,
        start_date: date,
        end_date: date,
        requested_days: 1,
        compared_days: 1,
        ...topOverrides,
        days: [{ ...baseDay, date, ...overrides }],
    };
}

function quarterHour(
    day: string,
    hour: number,
    minute: number,
    forecast: number | null,
    actual: number | null,
) {
    const startMs = Date.parse(
        `${day}T${String(hour).padStart(2, "0")}:${String(minute).padStart(2, "0")}:00+03:00`,
    );
    const endMs = startMs + 15 * 60_000;
    const toOffset = (ms: number) =>
        new Date(ms + 3 * 3600_000).toISOString().replace("Z", "+03:00");
    const scored = actual !== null && forecast !== null;
    return {
        start: toOffset(startMs),
        end: toOffset(endMs),
        actual_energy_mwh: actual,
        forecast_energy_mwh: forecast,
        planned_energy_mwh: null,
        forecast_error_mwh: scored ? actual - forecast : null,
        plan_error_mwh: null,
        lower_error: null,
        provisional_production: false,
        outage: false,
        curtailed: false,
        scored,
    };
}

test("automatic past day requests performance once, shows comparison table and total, and today/tomorrow request none", async ({
    page,
}) => {
    await page.clock.setFixedTime(clockNow);
    await mockPublishedForecast(page, "tr");
    await routeHourlyForecast(page, (query) => ({
        ...publishedForecast(60),
        date: query.get("date") ?? methodDate,
    }));

    let releaseComparison!: () => void;
    const comparisonGate = new Promise<void>((resolve) => {
        releaseComparison = resolve;
    });
    const performanceRequests: URLSearchParams[] = [];
    await page.route("**/plants/21/performance/**", async (route) => {
        const query = new URL(route.request().url()).searchParams;
        // The days beside it are read ahead; see neighbour-days.spec.ts.
        if (query.get("start_date") === methodDate)
            performanceRequests.push(query);
        await comparisonGate;
        await route.fulfill({
            json: answer("PerformanceOutput", singleDayComparison(methodDate)),
        });
    });

    await page.goto(`${forecastPath}?date=${methodDate}`);

    // While performance is still loading, forecast total (12,00) must not flash and loading status appears.
    await expect(
        page.getByRole("status").filter({ hasText: "Yükleniyor…" }),
    ).toBeVisible();
    await expect(page.locator(".day-total")).toHaveCount(0);
    await expect(page.getByRole("table")).toHaveCount(0);

    releaseComparison();

    const table = page.getByRole("table");
    await expect(table).toBeVisible();
    await expect(table.locator("tbody th").first()).toContainText("Üretim");
    await expect(table.locator("tbody")).toContainText("Tahmin");
    await expect(table.locator("tbody")).toContainText("Fark");
    // hourlyComparison() has a missing output hour [1, null], so output total is omitted while Forecast total (131,000) is shown.
    await expect(page.locator(".day-total")).toHaveCount(0);
    await expect(page.locator(".day-totals")).toContainText("131,000");
    await expect(page.locator(".day-totals")).toContainText("Geçici üretim");

    expect(performanceRequests).toHaveLength(1);
    expect(performanceRequests[0]!.get("start_date")).toBe(methodDate);
    expect(performanceRequests[0]!.get("end_date")).toBe(methodDate);
    expect(performanceRequests[0]!.has("forecast_time")).toBe(false);

    // Switch to today and tomorrow: no new performance requests.
    await page.getByRole("button", { name: "Bugün", exact: true }).click();
    await expect(page.locator(".day-total")).toContainText("12,000");
    await expect(
        page.getByRole("table").locator("tbody th").first(),
    ).toHaveText("Tahmin");

    await page.getByRole("button", { name: "Yarın", exact: true }).click();
    await expect(page.locator(".day-total")).toContainText("12,000");

    expect(performanceRequests).toHaveLength(1);
});

test("missing forecast hour hides total and reads Değer yok., unarrived meter shows notice", async ({
    page,
}) => {
    await mockHourlyComparison(page, "tr", "admin", () =>
        singleDayComparison(methodDate, {
            compared_intervals: 0,
            reason: "production_not_in_yet",
            provisional_production: "none",
            hours: [
                comparisonHour(methodDate, 9, 10, null),
                comparisonHour(methodDate, 10, null, null),
            ],
        }),
    );
    const partialForecast = publishedForecast(60);
    partialForecast.result = {
        ...partialForecast.result!,
        complete: false,
        energy_mwh: null,
        intervals: [
            partialForecast.result!.intervals![0]!,
            {
                ...partialForecast.result!.intervals![0]!,
                start: `${methodDate}T07:00:00Z`,
                end: `${methodDate}T08:00:00Z`,
                mean_power_mw: null,
                energy_mwh: null,
            },
        ],
    };
    await routeHourlyForecast(page, () => partialForecast);

    await page.goto(`${forecastPath}?date=${methodDate}`);

    await expect(
        page.getByRole("status").filter({ hasText: "Üretim henüz gelmedi" }),
    ).toBeVisible();
    await expect(page.locator(".day-total")).toHaveCount(0);
    await expect(
        page
            .getByRole("status")
            .filter({ hasText: "Bazı saatlerin verisi eksik." }),
    ).toBeVisible();

    const missingCell = page
        .getByRole("table")
        .locator("tbody tr")
        .first()
        .locator("td")
        .nth(1);
    await expect(missingCell.locator('[aria-hidden="true"]')).toHaveText("—");
    await expect(missingCell.locator(".sr-only")).toHaveText("Değer yok.");
    await expect(missingCell).not.toContainText("0");
});

test("past day with no forecast still shows existing notice and output table", async ({
    page,
}) => {
    await mockHourlyComparison(page, "tr", "admin", () =>
        singleDayComparison(methodDate, {
            compared_intervals: 0,
            reason: "forecast_not_available",
            provisional_production: "none",
            hours: [comparisonHour(methodDate, 10, null, 8.5)],
        }),
    );
    await routeHourlyForecast(page, () => missingForecast(methodDate));

    await page.goto(`${forecastPath}?date=${methodDate}`);

    await expect(page.getByText("Tahmin yok")).toBeVisible();
    const table = page.getByRole("table");
    await expect(table).toBeVisible();
    await expect(table.locator("tbody th").first()).toContainText("Üretim");
    await expect(table.locator("tbody tr").first()).toContainText("8,500");
});

test("past day allows active confirmation from Forecast to supersede official KGÜP and shows output minus each", async ({
    page,
}) => {
    await mockHourlyComparison(page, "tr", "admin", () =>
        singleDayComparison(methodDate, {
            provisional_production: "none",
            hours: [
                {
                    ...comparisonHour(methodDate, 10, 5, 4.5),
                    planned_energy_mwh: 6,
                },
                {
                    ...comparisonHour(methodDate, 11, 4, 3.5),
                    planned_energy_mwh: 5,
                },
            ],
        }),
    );
    const base = publishedForecast(60);
    await routeHourlyForecast(page, () => ({
        ...base,
        kgup_eligible: true,
        reference: {
            kind: "confirmed" as const,
            at: "2026-11-10T11:30:00Z",
            hours: [
                {
                    start: `${methodDate}T07:00:00Z`,
                    energy_mwh: 5.5,
                    delta_mwh: -0.5,
                },
                {
                    start: `${methodDate}T08:00:00Z`,
                    energy_mwh: 4.5,
                    delta_mwh: -0.5,
                },
            ],
        },
    }));

    await page.goto(`${forecastPath}?date=${methodDate}`);

    // Primary total is output (4.5 + 3.5 = 8.000); confirmed KGÜP (5.5 + 4.5 = 10.000) supersedes official (11.000).
    await expect(page.locator(".day-total")).toContainText("8,000");
    await expect(page.locator(".day-totals")).toContainText("Kayıtlı");
    await expect(page.locator(".day-totals")).toContainText("10,000");
    await expect(page.locator(".day-totals")).toContainText("−2,000");
    await expect(page.locator(".day-totals")).toContainText("9,000");
    await expect(page.locator(".day-totals")).toContainText("−1,000");
});

test("a chosen time keeps the forecast table and total without requesting performance", async ({
    page,
}) => {
    await page.clock.setFixedTime(clockNow);
    const account = await mockApi(page);
    await page.route("**/api/session/", (route) =>
        route.fulfill({
            json: { ...sessionIdentity(account.current), language: "tr" },
        }),
    );
    const options = [
        {
            forecast_id: 1,
            fetched_at: forecastIssue.issued_at,
            slot_at: forecastIssue.slot_at,
        },
        {
            forecast_id: 2,
            fetched_at: "2026-11-10T07:15:00Z",
            slot_at: "2026-11-10T07:00:00Z",
        },
    ];
    await routeHourlyForecast(page, (query) => {
        const chosenId = Number(query.get("forecast_id")) || 1;
        const base = publishedForecast(60);
        return {
            ...base,
            selection: {
                mode: query.get("forecast_id")
                    ? ("manual" as const)
                    : ("auto" as const),
                rule: "latest" as const,
                forecast_id: chosenId,
                options,
            },
            forecast_update: {
                state: "updated" as const,
                updated_at: "2026-11-10T10:00:00Z",
                late: false,
            },
        };
    });

    const performanceRequests: URLSearchParams[] = [];
    await page.route("**/plants/21/performance/**", (route) => {
        const query = new URL(route.request().url()).searchParams;
        // The days beside it are read ahead; see neighbour-days.spec.ts.
        if (query.get("start_date") === methodDate)
            performanceRequests.push(query);
        return route.fulfill({
            json: answer("PerformanceOutput", singleDayComparison(methodDate)),
        });
    });

    // 1. Chosen update id
    await page.goto(`${forecastPath}?date=${methodDate}&forecast=2`);
    await expect(page.locator(".day-total")).toContainText("12,000");
    await expect(
        page.getByRole("table").locator("tbody th").first(),
    ).toHaveText("Tahmin");
    expect(performanceRequests).toHaveLength(0);

    // 2. The default
    await page.goto(`${forecastPath}?date=${methodDate}`);
    await expect(page.locator(".day-totals")).toContainText("131,000");
    await expect(
        page.getByRole("table").locator("tbody th").first(),
    ).toContainText("Üretim");
    expect(performanceRequests).toHaveLength(1);
});

test("failed comparison read keeps the forecast table and retries cleanly", async ({
    page,
}) => {
    await page.clock.setFixedTime(clockNow);
    await mockPublishedForecast(page, "tr");

    let attempts = 0;
    await page.route("**/plants/21/performance/**", (route) => {
        // The days beside it are read ahead; see neighbour-days.spec.ts.
        const shown = route.request().url().includes(`=${methodDate}`);
        if (shown) attempts += 1;
        if (attempts === 1) {
            return route.fulfill({
                status: 503,
                json: errorBody("busy", "Karşılaştırma geçici olarak yok."),
            });
        }
        return route.fulfill({
            json: answer("PerformanceOutput", singleDayComparison(methodDate)),
        });
    });

    await page.goto(`${forecastPath}?date=${methodDate}`);

    const errorAlert = page.locator(".notice.error[role='alert']");
    await expect(errorAlert).toContainText("Karşılaştırma geçici olarak yok.");
    await expect(page.locator(".day-total")).toContainText("12,000");
    await expect(
        page.getByRole("table").locator("tbody th").first(),
    ).toHaveText("Tahmin");

    await page.getByRole("button", { name: "Tekrar dene" }).click();

    await expect(errorAlert).toHaveCount(0);
    await expect(page.locator(".day-totals")).toContainText("131,000");
    await expect(
        page.getByRole("table").locator("tbody th").first(),
    ).toContainText("Üretim");
    expect(attempts).toBe(2);
});

test("yesterday's compared hours are read again with the forecast, and a failed re-read says so", async ({
    page,
}) => {
    await page.clock.install({ time: clockNow });
    await mockPublishedForecast(page, "tr");
    await routeHourlyForecast(page, (query) => ({
        ...publishedForecast(60),
        date: query.get("date") ?? methodDate,
    }));
    let forecast = 9;
    let fails = false;
    const reads: string[] = [];
    await page.route("**/plants/21/performance/**", (route) => {
        const day = new URL(route.request().url()).searchParams.get(
            "start_date",
        )!;
        reads.push(day);
        return fails
            ? route.fulfill({
                  status: 503,
                  json: errorBody("busy", "Sunucu meşgul."),
              })
            : route.fulfill({
                  json: answer(
                      "PerformanceOutput",
                      singleDayComparison(day, {
                          hours: [comparisonHour(day, 10, forecast, 8)],
                      }),
                  ),
              });
    });
    await page.goto(`${forecastPath}?date=${methodDate}`);
    await expect(page.locator(".day-total")).toContainText("8,000");
    await expect(page.locator(".day-totals")).toContainText("9,000");

    forecast = 7;
    await page.clock.fastForward(301_000);
    await expect(page.locator(".day-totals")).toContainText("7,000");

    fails = true;
    await page.clock.fastForward(301_000);
    await expect(page.locator(".notice.error[role='alert']")).toContainText(
        "Sunucu meşgul.",
    );
    await expect(page.locator(".day-totals")).toContainText("7,000");

    // An older day's meter is settled: it is read as it is opened and not again.
    fails = false;
    forecast = 6;
    await page.getByRole("button", { name: "Önceki gün" }).click();
    await expect(page).toHaveURL(/date=2026-11-10$/);
    await expect(page.locator(".day-totals")).toContainText("6,000");
    reads.length = 0;
    await page.clock.fastForward(601_000);
    await expect(page.locator(".day-totals")).toContainText("6,000");
    expect(reads).not.toContain("2026-11-10");
});

test("quarter-hour past day shows collapsed hour rows that open to quarters", async ({
    page,
}) => {
    const quarters = [
        quarterHour(methodDate, 10, 0, 1.25, 1.0),
        quarterHour(methodDate, 10, 15, 1.5, 1.4),
        quarterHour(methodDate, 10, 30, 1.75, 1.8),
        quarterHour(methodDate, 10, 45, 2.0, 2.1),
    ];
    await mockHourlyComparison(page, "tr", "admin", () =>
        singleDayComparison(
            methodDate,
            {
                compared_intervals: 4,
                provisional_production: "none",
                hours: quarters,
            },
            {
                comparison_interval_minutes: 15,
            },
        ),
    );
    await routeHourlyForecast(page, () =>
        answer("PlantForecastOutput", {
            ...publishedForecast(60),
            timezone: region.timezone,
        }),
    );

    await page.goto(`${forecastPath}?date=${methodDate}`);

    await expect(page.locator(".day-total")).toContainText("6,300");
    await expect(page.locator(".day-totals")).toContainText("6,500");
    const table = page.getByRole("table");
    const hourToggle = table.getByRole("button", { name: /10:00.*11:00/ });
    await expect(hourToggle).toHaveAttribute("aria-expanded", "false");
    await expect(table.locator("tr.forecast-quarter-row")).toHaveCount(0);

    await hourToggle.click();

    await expect(hourToggle).toHaveAttribute("aria-expanded", "true");
    await expect(table.locator("tr.forecast-quarter-row")).toHaveCount(4);
    await expect(
        table.locator("tr.forecast-quarter-row").first(),
    ).toContainText("10:00–10:15");
});

test("past day comparison fits 390 px without horizontal scroll or accessibility violations", async ({
    page,
}) => {
    await page.setViewportSize({ width: 390, height: 844 });
    await mockHourlyComparison(page, "tr", "admin", () =>
        singleDayComparison(methodDate),
    );
    await routeHourlyForecast(page, () => publishedForecast(60));

    await page.goto(`${forecastPath}?date=${methodDate}`);

    await expect(page.getByRole("table").locator("thead th")).toHaveText([
        "MWh",
        "Üretim",
        "Tahmin",
        "Fark",
    ]);

    const overflow = await page.evaluate(
        () =>
            document.documentElement.scrollWidth -
            document.documentElement.clientWidth,
    );
    expect(overflow).toBeLessThanOrEqual(0);
    expect(await accessibilityViolations(page)).toEqual([]);
});

test("past day offers a direct one-click link to Comparison preserving the selected date on phone and desktop, and hides it on today/tomorrow", async ({
    page,
}) => {
    await page.clock.setFixedTime(clockNow);
    await mockPublishedForecast(page, "tr");
    await routeHourlyForecast(page, (query) => ({
        ...publishedForecast(60),
        date: query.get("date") ?? methodDate,
    }));
    await page.route("**/plants/21/performance/**", (route) => {
        const query = new URL(route.request().url()).searchParams;
        const start = query.get("start_date") ?? methodDate;
        return route.fulfill({
            json: answer("PerformanceOutput", singleDayComparison(start)),
        });
    });

    await page.setViewportSize({ width: 390, height: 844 });
    await page.goto(`${forecastPath}?date=${methodDate}`);

    const link = page.getByRole("link", {
        name: "Karşılaştırmada aç",
        exact: true,
    });
    await expect(link).toBeVisible();
    await expect(link).toHaveAttribute(
        "href",
        `${plantPath}/production/?view=comparison&start=${methodDate}&end=${methodDate}`,
    );

    // No new top-level tab added: tabs remain strictly the four plant sections.
    await expect(
        page
            .getByRole("navigation", { name: "Santral bölümleri" })
            .getByRole("button"),
    ).toHaveCount(4);

    // Today and tomorrow hide the past-day comparison link.
    await page.getByRole("button", { name: "Bugün", exact: true }).click();
    await expect(link).toHaveCount(0);
    await page.getByRole("button", { name: "Yarın", exact: true }).click();
    await expect(link).toHaveCount(0);

    // Return to past day and follow the link directly to Comparison for that exact date.
    await page.getByRole("button", { name: "Dün", exact: true }).click();
    await expect(link).toBeVisible();
    await link.click();
    await expect(page).toHaveURL(
        new RegExp(
            `/plants/11/production/\\?view=comparison&start=${methodDate}&end=${methodDate}$`,
        ),
    );
    await expect(
        page.getByRole("heading", { name: "Karşılaştırma", exact: true }),
    ).toBeVisible();
    await expect(page.getByRole("table").first()).toBeVisible();

    const overflow = await page.evaluate(
        () =>
            document.documentElement.scrollWidth -
            document.documentElement.clientWidth,
    );
    expect(overflow).toBeLessThanOrEqual(0);
    expect(await accessibilityViolations(page)).toEqual([]);
});

import type { components } from "../../src/lib/schema";
import type { Page } from "@playwright/test";
import {
    answer,
    comparisonEvidence,
    mockApi,
    paged,
    region,
    sessionIdentity,
    tenantRow,
    type Mock,
} from "./workspace";

type Schemas = components["schemas"];
type HourlyAnswer = Omit<Mock<Schemas["PerformanceOutput"]>, "days"> & {
    days: (Omit<Mock<Schemas["PerformanceDay"]>, "hours"> & {
        hours: Schemas["PerformanceHour"][];
    })[];
};

export const forecastIssue = {
    slot_at: "2026-11-10T06:00:00Z",
    issued_at: "2026-11-10T06:15:00Z",
} satisfies components["schemas"]["IssueOutput"];

export const methodDate = "2026-11-11";
export const retrospectiveDate = "2026-11-06";
export const plantPath = "/app/w/1/plants/11";

export function publishedForecast(resolution: 30 | 60) {
    const start = Date.parse("2026-11-11T06:00:00Z");
    const intervals = Array.from({ length: 60 / resolution }, (_, index) => ({
        start: new Date(start + index * resolution * 60_000).toISOString(),
        end: new Date(start + (index + 1) * resolution * 60_000).toISOString(),
        mean_power_mw: 12,
        energy_mwh: 12 * (resolution / 60),
    }));
    return {
        ...answer("PlantForecastOutput", {
            forecast_reasons: [],
            date: methodDate,
            timezone: region.timezone,
            freshness: "fresh",
            issue: forecastIssue,
            selection: {
                mode: "auto",
                rule: "latest",
                forecast_id: 1,
                options: [
                    {
                        forecast_id: 1,
                        fetched_at: forecastIssue.issued_at,
                        slot_at: forecastIssue.slot_at,
                    },
                ],
            },
            result: {
                complete: true,
                energy_mwh: 12,
                resolution_minutes: resolution,
                intervals,
            },
        }),
        retrospective: null,
    };
}

export function missingForecast(date: string) {
    return {
        ...publishedForecast(60),
        date,
        freshness: "missing" as const,
        unavailable_reason: "forecast_unavailable" as const,
        result: null,
        issue: null,
        selection: null,
        outage_scenario: null,
    };
}

export function retrospectiveForecast(
    date: string,
    resolution: 30 | 60,
    powers: (number | null)[] = [10, 0, 12],
) {
    const start = Date.parse(`${date}T07:00:00Z`);
    const intervals = powers.flatMap((power, hour) =>
        Array.from({ length: 60 / resolution }, (_, part) => {
            const begin = start + (hour * 60 + part * resolution) * 60_000;
            return {
                start: new Date(begin).toISOString(),
                end: new Date(begin + resolution * 60_000).toISOString(),
                mean_power_mw: power,
                energy_mwh: power == null ? null : (power * resolution) / 60,
                complete: power != null,
            };
        }),
    );
    const complete = powers.every((power) => power != null);
    const partial = powers.reduce<number>(
        (total, power) => total + (power ?? 0),
        0,
    );
    return {
        ...missingForecast(date),
        retrospective: {
            start: `${date}T00:00:00+03:00`,
            end: `${date}T23:00:00+03:00`,
            complete,
            energy_mwh: complete ? partial : null,
            partial_energy_mwh: partial,
            resolution_minutes: resolution,
            intervals,
        },
    };
}

// The Forecast page omits resolution_minutes so the API serves the plant's forecast interval.
export async function routeHourlyForecast(
    page: Page,
    respond: (query: URLSearchParams) => unknown,
) {
    const requests: URLSearchParams[] = [];
    await page.route("**/plants/21/forecast/**", (route) => {
        const parsedUrl = new URL(route.request().url());
        if (parsedUrl.pathname.endsWith("/forecast/export/")) {
            return route.fallback();
        }
        const query = parsedUrl.searchParams;
        requests.push(query);
        return query.get("resolution_minutes") === null
            ? route.fulfill({ json: respond(query) })
            : route.fulfill({
                  status: 400,
                  json: {
                      code: "invalid_request",
                      message:
                          "The Forecast page leaves resolution_minutes to the plant setting.",
                  },
              });
    });
    return requests;
}

export async function mockRetrospectiveForecast(
    page: Page,
    language: "en" | "tr",
    role: "admin" | "viewer",
    powers?: (number | null)[],
) {
    const account = await mockApi(page);
    await page.route("**/api/session/", (route) =>
        route.fulfill({
            json: { ...sessionIdentity(account.current), language },
        }),
    );
    await page.route("**/api/tenants/", (route) =>
        route.fulfill({
            json: paged([tenantRow({ id: 1, name: "Sunfield Energy", role })]),
        }),
    );
    return routeHourlyForecast(page, (query) => {
        const date = query.get("date") ?? retrospectiveDate;
        return query.get("selection_mode") === "best"
            ? missingForecast(date)
            : retrospectiveForecast(date, 60, powers);
    });
}

export async function mockPublishedForecast(page: Page, language: "en" | "tr") {
    const account = await mockApi(page);
    await page.route("**/api/session/", (route) =>
        route.fulfill({
            json: { ...sessionIdentity(account.current), language },
        }),
    );
    return routeHourlyForecast(page, () => publishedForecast(60));
}

export function comparisonHour(
    day: string,
    start: number,
    forecast: number | null,
    actual: number | null,
    options: {
        planned?: number | null;
        provisional?: boolean;
        outage?: boolean;
        curtailed?: boolean;
        scored?: boolean;
        lowerError?: "forecast" | "plan" | null;
    } = {},
): Schemas["PerformanceHour"] {
    const timestamp = (clock: number) =>
        `${day}T${String(clock).padStart(2, "0")}:00:00+03:00`;
    const planned = options.planned ?? null;
    const outage = options.outage ?? false;
    const curtailed = options.curtailed ?? false;
    const scored =
        options.scored ??
        (!outage && !curtailed && actual !== null && forecast !== null);
    const forecastError =
        scored && actual !== null && forecast !== null
            ? actual - forecast
            : null;
    const planError =
        scored && actual !== null && planned !== null ? actual - planned : null;
    let lowerError: "forecast" | "plan" | null = options.lowerError ?? null;
    if (
        options.lowerError === undefined &&
        scored &&
        forecastError !== null &&
        planError !== null
    ) {
        const fa = Math.abs(forecastError);
        const pa = Math.abs(planError);
        lowerError = fa < pa ? "forecast" : pa < fa ? "plan" : null;
    }
    return {
        start: timestamp(start),
        end: timestamp(start + 1),
        actual_energy_mwh: actual,
        forecast_energy_mwh: forecast,
        planned_energy_mwh: planned,
        forecast_error_mwh: forecastError,
        plan_error_mwh: planError,
        lower_error: lowerError,
        provisional_production: options.provisional ?? false,
        outage,
        curtailed,
        scored,
    };
}

export function methodComparison() {
    return answer("PerformanceOutput", {
        timezone: region.timezone,
        forecast_time: null,
        forecast_times: ["09:50", "08:50"],
        start_date: "2026-11-10",
        end_date: methodDate,
        comparison_interval_minutes: 60,
        requested_days: 2,
        compared_days: 2,
        compared_intervals: 2,
        plan_state: "none",
        all_provisional: false,
        forecast_error_total_mwh: 2,
        forecast_error_average_mwh: 1,
        forecast_error_share: 0.111,
        plan_error_total_mwh: null,
        plan_error_average_mwh: null,
        lower_error: null,
        days: [
            {
                date: "2026-11-10",
                reason: null,
                forecast_slot_at: "2026-11-09T06:00:00Z",
                provisional_production: "none",
                plan_state: "none",
                compared_intervals: 1,
                forecast_error_total_mwh: 0,
                forecast_error_average_mwh: 0,
                forecast_error_share: 0,
                plan_error_total_mwh: null,
                plan_error_average_mwh: null,
                lower_error: null,
                plan_matches_forecast: null,
                hours: [comparisonHour("2026-11-10", 11, 8, 8)],
            },
            {
                date: methodDate,
                reason: null,
                forecast_slot_at: forecastIssue.slot_at,
                provisional_production: "none",
                plan_state: "none",
                compared_intervals: 1,
                forecast_error_total_mwh: 2,
                forecast_error_average_mwh: 2,
                forecast_error_share: 0.2,
                plan_error_total_mwh: null,
                plan_error_average_mwh: null,
                lower_error: null,
                plan_matches_forecast: null,
                hours: [comparisonHour(methodDate, 11, 12, 10)],
            },
        ],
    });
}

export function hourlyComparison(): HourlyAnswer {
    const base = methodComparison();
    const earlier = "2026-11-10";
    const hours = [
        [1, null],
        [6, 7],
        [12, 12],
        [18, 15],
        [22, 0],
        [24, 25],
        [22, 21],
        [16, 17],
        [8, 10],
        [2, 2.5],
    ] as const;
    return {
        ...base,
        timezone: "Europe/Istanbul",
        start_date: "2026-11-09",
        end_date: methodDate,
        requested_days: 3,
        compared_days: 2,
        compared_intervals: 12,
        plan_state: "none",
        all_provisional: false,
        forecast_error_total_mwh: 42,
        forecast_error_average_mwh: 3.5,
        forecast_error_share: 0.239,
        plan_error_total_mwh: null,
        plan_error_average_mwh: null,
        lower_error: null,
        days: [
            {
                date: "2026-11-09",
                evidence: comparisonEvidence(),
                reason: "forecast_not_available",
                forecast_slot_at: null,
                provisional_production: "none",
                plan_state: "none",
                compared_intervals: 0,
                forecast_error_total_mwh: null,
                forecast_error_average_mwh: null,
                forecast_error_share: null,
                plan_error_total_mwh: null,
                plan_error_average_mwh: null,
                lower_error: null,
                plan_matches_forecast: null,
                hours: [],
            },
            {
                date: earlier,
                reason: null,
                forecast_slot_at: "2026-11-09T06:00:00Z",
                provisional_production: "none",
                evidence: comparisonEvidence(),
                plan_state: "none",
                compared_intervals: 3,
                forecast_error_total_mwh: 10.5,
                forecast_error_average_mwh: 3.5,
                forecast_error_share: 0.186,
                plan_error_total_mwh: null,
                plan_error_average_mwh: null,
                lower_error: null,
                plan_matches_forecast: null,
                hours: [
                    comparisonHour(earlier, 11, 20, 16.5),
                    comparisonHour(earlier, 12, 22, 25.5),
                    comparisonHour(earlier, 13, 18, 14.5),
                ],
            },
            {
                date: methodDate,
                reason: null,
                forecast_slot_at: forecastIssue.slot_at,
                provisional_production: "some",
                evidence: comparisonEvidence("some"),
                plan_state: "none",
                compared_intervals: 9,
                forecast_error_total_mwh: 31.5,
                forecast_error_average_mwh: 3.5,
                forecast_error_share: 0.264,
                plan_error_total_mwh: null,
                plan_error_average_mwh: null,
                lower_error: null,
                plan_matches_forecast: null,
                hours: hours.map(([forecast, actual], index) =>
                    comparisonHour(methodDate, index + 7, forecast, actual, {
                        provisional: index === 9,
                    }),
                ),
            },
        ],
    };
}

export async function mockHourlyComparison(
    page: Page,
    language: "en" | "tr",
    role: "admin" | "viewer",
    respond: (query: URLSearchParams) => HourlyAnswer = hourlyComparison,
) {
    await page.clock.setFixedTime(new Date("2026-11-12T12:00:00Z"));
    const account = await mockApi(page);
    await page.route("**/api/session/", (route) =>
        route.fulfill({
            json: { ...sessionIdentity(account.current), language },
        }),
    );
    await page.route("**/api/tenants/", (route) =>
        route.fulfill({
            json: paged([tenantRow({ id: 1, name: "Sunfield Energy", role })]),
        }),
    );
    const requests: URLSearchParams[] = [];
    await page.route("**/plants/21/performance/**", (route) => {
        const query = new URL(route.request().url()).searchParams;
        requests.push(query);
        return route.fulfill({
            json: answer("PerformanceOutput", {
                ...respond(query),
                forecast_time: query.get("forecast_time"),
            }),
        });
    });
    return requests;
}

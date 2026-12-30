import { expect, test } from "@playwright/test";
import {
    calculatedAfterwardsRange,
    comparedQuarterHours,
    comparisonForecastTotal,
    provisionalRange,
    type ComparisonDayData,
} from "../src/features/forecast/comparison-figures";
import { comparisonHour } from "./support/forecast-series";
import { missingPerformanceDay } from "./support/workspace";

const base: ComparisonDayData = {
    ...missingPerformanceDay("2026-11-11"),
    reason: null,
};

const produced = (
    date: string,
    provisional: ComparisonDayData["provisional_production"],
): ComparisonDayData => ({
    ...base,
    date,
    provisional_production: provisional,
    hours: [comparisonHour(date, 11, 12, 10)],
});
const waiting = (date: string): ComparisonDayData => ({
    ...missingPerformanceDay(date, "production_not_in_yet"),
    hours: [comparisonHour(date, 11, 12, null)],
});

function quarters(from: string, count: number): ComparisonDayData["hours"] {
    const start = Date.parse(from);
    const at = (index: number) =>
        new Date(start + index * 15 * 60_000).toISOString();
    return Array.from({ length: count }, (_, index) => ({
        ...comparisonHour("2026-11-11", 11, 0.3, 0.1),
        start: at(index),
        end: at(index + 1),
    }));
}

test("provisional production is said once from its first day to the last day with production", () => {
    expect(
        provisionalRange([
            produced("2026-11-08", "none"),
            produced("2026-11-09", "some"),
            produced("2026-11-10", "all"),
            waiting("2026-11-11"),
        ]),
    ).toEqual({ kind: "since", date: "2026-11-09" });
});

test("provisional production in the middle, on every day or nowhere names no first day", () => {
    const [first, second, third] = ["2026-11-08", "2026-11-09", "2026-11-10"];
    expect(
        provisionalRange([
            produced(first, "none"),
            produced(second, "all"),
            produced(third, "none"),
        ]),
    ).toEqual({ kind: "scattered" });
    expect(
        provisionalRange([
            waiting(first),
            produced(second, "all"),
            produced(third, "all"),
        ]),
    ).toEqual({ kind: "all" });
    expect(
        provisionalRange([produced(first, "none"), waiting(second)]),
    ).toEqual({ kind: "none" });
});

test("days calculated afterwards are said once up to the last of them", () => {
    const forecast = (
        date: string,
        calculatedAfterwards: boolean,
    ): ComparisonDayData => ({
        ...base,
        date,
        forecast_slot_at: `${date}T05:40:00Z`,
        forecast_calculated_afterwards: calculatedAfterwards,
    });
    const [first, second, third] = ["2026-11-08", "2026-11-09", "2026-11-10"];
    const withoutForecast = missingPerformanceDay(
        "2026-11-11",
        "forecast_not_available",
    );
    expect(
        calculatedAfterwardsRange([
            forecast(first, true),
            forecast(second, true),
            forecast(third, false),
        ]),
    ).toEqual({ kind: "until", date: second });
    expect(
        calculatedAfterwardsRange([
            forecast(first, true),
            forecast(second, true),
            withoutForecast,
        ]),
    ).toEqual({ kind: "all" });
    expect(
        calculatedAfterwardsRange([
            forecast(first, true),
            forecast(second, false),
            forecast(third, true),
        ]),
    ).toEqual({ kind: "scattered" });
    expect(
        calculatedAfterwardsRange([forecast(first, false), withoutForecast]),
    ).toEqual({ kind: "none" });
});

test("an hour adds up its daylight quarters and keeps a missing one and a stopped one apart", () => {
    const hours = quarters("2026-11-11T07:45:00+03:00", 9);
    hours[2] = {
        ...hours[2]!,
        actual_energy_mwh: null,
        forecast_error_mwh: null,
        scored: false,
    };
    hours[3] = {
        ...hours[3]!,
        forecast_error_mwh: null,
        outage: true,
        scored: false,
    };
    const groups = comparedQuarterHours({ ...base, hours }, "Europe/Istanbul");

    expect(groups.map(({ quarters: rows }) => rows.length)).toEqual([1, 4, 4]);
    expect(groups.map(({ hour }) => hour)).toMatchObject([
        {
            start: "2026-11-11T04:00:00.000Z",
            end: "2026-11-11T05:00:00.000Z",
            forecast_error_mwh: -0.2,
            outage: false,
        },
        {
            actual_energy_mwh: null,
            forecast_energy_mwh: 1.2,
            forecast_error_mwh: null,
            outage: true,
        },
        {
            actual_energy_mwh: 0.4,
            forecast_energy_mwh: 1.2,
            planned_energy_mwh: null,
            forecast_error_mwh: -0.8,
            outage: false,
        },
    ]);
    expect(
        comparedQuarterHours({ ...base, hours: [] }, "Europe/Istanbul"),
    ).toEqual([]);
});

test("an hour with a curtailed quarter keeps its production and has no error", () => {
    const hours = quarters("2026-11-11T08:00:00+03:00", 4).map((quarter) => ({
        ...quarter,
        forecast_error_mwh: null,
        curtailed: true,
        scored: false,
    }));
    const [group] = comparedQuarterHours({ ...base, hours }, "Europe/Istanbul");

    expect(group!.hour).toMatchObject({
        actual_energy_mwh: 0.4,
        forecast_error_mwh: null,
        curtailed: true,
        outage: false,
        scored: false,
    });
});

test("comparisonForecastTotal sums in whole watt-hours and returns null when empty or missing a value", () => {
    expect(comparisonForecastTotal([])).toBeNull();
    expect(
        comparisonForecastTotal([
            { forecast_energy_mwh: 0.1 },
            { forecast_energy_mwh: 0.2 },
        ]),
    ).toBe(0.3);
    expect(
        comparisonForecastTotal([
            { forecast_energy_mwh: 0 },
            { forecast_energy_mwh: 0 },
        ]),
    ).toBe(0);
    expect(
        comparisonForecastTotal([
            { forecast_energy_mwh: 1.5 },
            { forecast_energy_mwh: null },
        ]),
    ).toBeNull();
});

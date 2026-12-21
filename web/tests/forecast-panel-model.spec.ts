import { expect, test } from "@playwright/test";
import {
    chartIntervals,
    scenarioIntervals,
    shownForecastTime,
} from "../src/features/forecast/panel/model";

const hour = (value: number) =>
    `2026-11-20T${String(value).padStart(2, "0")}:00:00.000Z`;
const interval = (start: number, power: number | null) => ({
    start: hour(start),
    end: hour(start + 1),
    mean_power_mw: power,
    energy_mwh: power,
});

test("a scenario adds its values to the interval with the same start", () => {
    const rows = [interval(6, 1), interval(7, 2)];
    expect(scenarioIntervals(rows, null)).toBe(rows);
    expect(
        scenarioIntervals(rows, [
            {
                ...interval(7, 0.5),
                quality_flags: ["clipped"],
            },
        ]),
    ).toEqual([
        {
            ...rows[0],
            affected_mean_power_mw: null,
            affected_energy_mwh: null,
            affected_quality_flags: undefined,
        },
        {
            ...rows[1],
            affected_mean_power_mw: 0.5,
            affected_energy_mwh: 0.5,
            affected_quality_flags: ["clipped"],
        },
    ]);
});

test("the chart shows the generation hours", () => {
    const rows = [
        interval(5, 0),
        interval(6, 1),
        interval(7, 0),
        interval(8, 2),
        interval(9, null),
    ];
    expect(chartIntervals(rows)).toEqual(rows.slice(1, 4));
    const night = [interval(5, 0), interval(6, 0), interval(7, null)];
    expect(chartIntervals(night)).toEqual(night.slice(0, 2));
    expect(chartIntervals([])).toEqual([]);
});

test("the published issue gives its update time when no forecast time is offered", () => {
    expect(
        shownForecastTime({
            issue: {
                slot_at: "2026-11-20T06:00:00.000Z",
                issued_at: "2026-11-20T06:05:00.000Z",
            },
            selection: null,
        }),
    ).toBe("2026-11-20T06:00:00.000Z");
});

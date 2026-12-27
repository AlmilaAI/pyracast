import { expect, test } from "@playwright/test";
import {
    chartIntervals,
    chartScale,
    daylightIntervals,
    displayedForecastVersion,
    forecastIntervals,
    quarterHourGroups,
    shownForecastTime,
    shownUpdateTime,
} from "../src/features/forecast/panel/model";

const hour = (value: number) =>
    `2026-11-20T${String(value).padStart(2, "0")}:00:00.000Z`;
const interval = (start: number, power: number | null) => ({
    start: hour(start),
    end: hour(start + 1),
    mean_power_mw: power,
    energy_mwh: power,
});

type Day = Parameters<typeof forecastIntervals>[0];

const dayOf = (
    result: ReturnType<typeof interval>[],
    stopped?: ReturnType<typeof interval>[],
    other?: ReturnType<typeof interval>[],
) =>
    ({
        result: { intervals: result },
        outage_scenario: stopped && { result: { intervals: stopped } },
        other_figure: other && {
            assumption: "outage_over",
            result: { intervals: other },
        },
    }) as unknown as Day;

test("the day holds the forecast with its full stops and the other figure beside it", () => {
    const rows = [interval(6, 1), interval(7, 2)];
    expect(forecastIntervals(dayOf(rows))).toBe(rows);
    expect(
        forecastIntervals(dayOf(rows, [interval(7, 0)], [interval(7, 3)])),
    ).toEqual([
        {
            ...interval(6, null),
            other_mean_power_mw: null,
            other_energy_mwh: null,
        },
        { ...interval(7, 0), other_mean_power_mw: 3, other_energy_mwh: 3 },
    ]);
});

test("a loss of a part of the plant has another figure without a full stop", () => {
    expect(
        forecastIntervals(dayOf([interval(7, 2)], undefined, [interval(7, 3)])),
    ).toEqual([
        { ...interval(7, 2), other_mean_power_mw: 3, other_energy_mwh: 3 },
    ]);
});

test("an outage of unknown effect changes no figure of the day", () => {
    const rows = [interval(7, 2)];
    const day = dayOf(rows, [interval(7, null)]);
    day.outage_scenario!.status = "unknown_impact";
    expect(forecastIntervals(day)).toBe(rows);
});

test("hours with sun stay listed on a day a stop leaves at zero", () => {
    const unstopped = [interval(6, 0), interval(7, 2), interval(8, 1)];
    const stopped = unstopped.map((row) => ({
        ...row,
        mean_power_mw: 0,
        energy_mwh: 0,
    }));
    expect(chartIntervals(stopped, unstopped)).toEqual(stopped.slice(1));
});

test("the file lists the hours that touch daylight, whatever they hold", () => {
    const rows = [
        interval(5, 7),
        interval(6, 0),
        interval(7, null),
        interval(8, 2),
        interval(9, 7),
    ];
    const daylight = {
        status: "normal" as const,
        windows: [
            { start: "2026-11-20T06:30:00Z", end: "2026-11-20T08:30:00Z" },
        ],
    };
    expect(daylightIntervals(rows, daylight)).toEqual(rows.slice(1, 4));
    expect(
        daylightIntervals(rows, { status: "polar_night", windows: [] }),
    ).toEqual([]);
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

test("the chart's scale has two or three round values and holds the tallest bar", () => {
    expect(chartScale(11.798)).toEqual({
        top: 15,
        values: [5, 10, 15],
        decimals: 0,
    });
    expect(chartScale(2140)).toEqual({
        top: 3000,
        values: [1000, 2000, 3000],
        decimals: 0,
    });
    expect(chartScale(0.6)).toMatchObject({ decimals: 1 });
    expect(chartScale(0)).toEqual({ top: 1, values: [], decimals: 0 });
    for (let peak = 0.001; peak < 100_000; peak *= 1.07) {
        const { top, values } = chartScale(peak);
        expect(top * (1 + 1e-9)).toBeGreaterThanOrEqual(peak);
        expect(top).toBeLessThan(peak * 2);
        expect([2, 3]).toContain(values.length);
    }
});

test("only the updated version has an update time", () => {
    const updatedAt = "2026-11-20T08:42:00Z";
    const time = (showing: boolean, updated: string | null = updatedAt) =>
        shownUpdateTime({
            forecast_update: {
                state: "updated",
                updated_at: updated,
                as_issued_available: updated !== null,
                showing_as_issued: showing,
            },
        });
    expect(time(false)).toBe(updatedAt);
    expect(time(true)).toBeUndefined();
    expect(time(false, null)).toBeUndefined();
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

test("failed update owns the displayed time even when showing as-issued, and pending update keeps last committed time", () => {
    const slotAt = "2026-11-20T05:40:00Z";
    const issuedAt = "2026-11-20T05:45:00Z";
    const committedAt = "2026-11-20T07:15:00Z";

    // Showing as-issued while a subsequent update failed: warning owns the time exclusively.
    expect(
        displayedForecastVersion(
            {
                issue: { slot_at: slotAt, issued_at: issuedAt },
                selection: null,
                forecast_update: {
                    state: "failed",
                    updated_at: issuedAt,
                    as_issued_available: true,
                    showing_as_issued: true,
                },
            },
            { isPast: false, retrying: false, canToggleAsIssued: true },
        ),
    ).toEqual({
        time: { kind: "warning", at: issuedAt, retrying: false },
        updating: false,
        asIssuedToggle: { showingAsIssued: true, at: slotAt },
    });

    // Pending second update with as-issued link available: last committed time stays displayed.
    expect(
        displayedForecastVersion(
            {
                issue: { slot_at: slotAt, issued_at: issuedAt },
                selection: null,
                forecast_update: {
                    state: "updating",
                    updated_at: committedAt,
                    as_issued_available: true,
                    showing_as_issued: false,
                },
            },
            { isPast: false, retrying: false, canToggleAsIssued: true },
        ),
    ).toEqual({
        time: { kind: "updated", at: committedAt },
        updating: true,
        asIssuedToggle: { showingAsIssued: false, at: slotAt },
    });
});

test("unknown-impact single series keeps known full-stop zeros alongside unknown nulls and unaffected values", () => {
    const normal = [interval(7, 3), interval(8, 4), interval(11, 5)];
    const affected = [interval(7, 0), interval(8, 4), interval(11, null)];
    const single = chartIntervals(
        forecastIntervals(dayOf(normal, affected)),
        normal,
    );
    expect(single.map((r) => [r.mean_power_mw, r.energy_mwh])).toEqual([
        [0, 0],
        [4, 4],
        [null, null],
    ]);

    const q = (h: number, m: number, value: number | null) => {
        const start = new Date(Date.UTC(2026, 10, 20, h, m)).toISOString();
        const end = new Date(Date.UTC(2026, 10, 20, h, m + 15)).toISOString();
        return {
            start,
            end,
            mean_power_mw: value == null ? null : value * 4,
            energy_mwh: value,
        };
    };
    const qNormal = [
        ...[0, 15, 30, 45].map((m) => q(7, m, 1)),
        ...[0, 15, 30, 45].map((m) => q(8, m, 2)),
        ...[0, 15, 30, 45].map((m) => q(9, m, 1.5)),
    ];
    const qAffected = [
        ...[0, 15, 30, 45].map((m) => q(7, m, 0)),
        ...[0, 15, 30, 45].map((m) => q(8, m, 2)),
        ...[0, 15, 30, 45].map((m) => q(9, m, null)),
    ];
    const groups = quarterHourGroups(
        forecastIntervals(dayOf(qNormal, qAffected)),
        {
            date: "2026-11-20",
            timezone: "UTC",
            start: "2026-11-20T00:00:00Z",
            end: "2026-11-21T00:00:00Z",
        },
        qNormal,
    );
    expect(groups.map((g) => g.energy_mwh)).toEqual([0, 8, null]);
});

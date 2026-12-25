import { expect, test } from "@playwright/test";
import {
    buildPlanColumn,
    canCopyPlanDay,
    filesPlanOnDay,
    regimeInForceOn,
} from "../src/features/forecast/panel/plan-column";
import type { components } from "../src/lib/schema";
import {
    defaultDisplayUnits,
    licensed100MwUnits,
    unlicensed800KwUnits,
} from "./support/workspace";

type Schemas = components["schemas"];
type RegimeRow = Schemas["RegimeRowOutput"];
type ForecastResult = Schemas["PlantForecastResultOutput"];

const DAY = "2026-11-15";
const DAY_START_MS = Date.parse("2026-11-14T21:00:00.000Z"); // 2026-11-15 00:00 +03:00
const HOUR_MS = 3_600_000;
const QUARTER_MS = 15 * 60_000;

function regimeRow(overrides: Partial<RegimeRow> = {}): RegimeRow {
    return {
        entry: 1,
        first_day: "2026-01-01",
        state: "current",
        licence_kind: "licensed",
        licence_power_mwe: 50,
        connection_power_mw: 50,
        seller: "self",
        seller_other: null,
        scheme: "market",
        scheme_ends_on: null,
        purchase_start: null,
        grid_level: "transmission",
        feeds_consumer_at_connection_point: null,
        field_sources: {},
        warnings: [],
        ...overrides,
    };
}

function hourlyResult(
    energyAt: (hour: number) => number | null,
    overrides: Partial<ForecastResult> = {},
): ForecastResult {
    return {
        start: new Date(DAY_START_MS).toISOString(),
        end: new Date(DAY_START_MS + 24 * HOUR_MS).toISOString(),
        resolution_minutes: 60,
        complete: true,
        limit_mw: 100,
        daylight: {
            status: "normal",
            windows: [
                {
                    start: new Date(
                        DAY_START_MS + 7 * HOUR_MS + 15 * 60_000,
                    ).toISOString(),
                    end: new Date(
                        DAY_START_MS + 16 * HOUR_MS + 45 * 60_000,
                    ).toISOString(),
                },
            ],
        },
        intervals: Array.from({ length: 24 }, (_, hour) => {
            const energy = energyAt(hour);
            return {
                start: new Date(DAY_START_MS + hour * HOUR_MS).toISOString(),
                end: new Date(
                    DAY_START_MS + (hour + 1) * HOUR_MS,
                ).toISOString(),
                mean_power_mw: energy,
                energy_mwh: energy,
            };
        }),
        ...overrides,
    };
}

function quarterResult(
    energyAt: (hour: number, quarter: number) => number | null,
    overrides: Partial<ForecastResult> = {},
): ForecastResult {
    const intervals = [];
    for (let hour = 0; hour < 24; hour += 1) {
        for (let quarter = 0; quarter < 4; quarter += 1) {
            const start = DAY_START_MS + hour * HOUR_MS + quarter * QUARTER_MS;
            const energy = energyAt(hour, quarter);
            intervals.push({
                start: new Date(start).toISOString(),
                end: new Date(start + QUARTER_MS).toISOString(),
                mean_power_mw: energy == null ? null : energy * 4,
                energy_mwh: energy,
            });
        }
    }
    return {
        start: new Date(DAY_START_MS).toISOString(),
        end: new Date(DAY_START_MS + 24 * HOUR_MS).toISOString(),
        resolution_minutes: 15,
        complete: true,
        limit_mw: 100,
        daylight: {
            status: "normal",
            windows: [
                {
                    start: new Date(
                        DAY_START_MS + 7 * HOUR_MS + 22 * 60_000,
                    ).toISOString(),
                    end: new Date(
                        DAY_START_MS + 16 * HOUR_MS + 40 * 60_000,
                    ).toISOString(),
                },
            ],
        },
        intervals,
        ...overrides,
    };
}

test("plant plan eligibility mirrors files_plan across licence, grid, seller, dated rows and timezone", () => {
    const licensed = { revision: 1, rows: [regimeRow()] };
    const unlicensedTransmission = {
        revision: 1,
        rows: [
            regimeRow({
                licence_kind: "unlicensed",
                grid_level: "transmission",
                seller: "incumbent_supplier",
            }),
        ],
    };
    const unlicensedAggregator = {
        revision: 1,
        rows: [
            regimeRow({
                licence_kind: "unlicensed",
                grid_level: "distribution",
                seller: "aggregator",
            }),
        ],
    };
    const unlicensedDistribution = {
        revision: 1,
        rows: [
            regimeRow({
                licence_kind: "unlicensed",
                grid_level: "distribution",
                seller: "incumbent_supplier",
            }),
        ],
    };

    expect(
        filesPlanOnDay("Europe/Istanbul", licensed, licensed100MwUnits, DAY),
    ).toBe(true);
    expect(
        filesPlanOnDay(
            "Europe/Istanbul",
            unlicensedTransmission,
            unlicensed800KwUnits,
            DAY,
        ),
    ).toBe(true);
    expect(
        filesPlanOnDay(
            "Europe/Istanbul",
            unlicensedAggregator,
            unlicensed800KwUnits,
            DAY,
        ),
    ).toBe(true);
    expect(
        filesPlanOnDay(
            "Europe/Istanbul",
            unlicensedDistribution,
            unlicensed800KwUnits,
            DAY,
        ),
    ).toBe(false);
    // Unrecorded regime defaults to filing in Turkey, matching Python files_plan(tz, None).
    expect(
        filesPlanOnDay("Europe/Istanbul", null, defaultDisplayUnits, DAY),
    ).toBe(true);
    // Future-only regime rows mean no row is in force on DAY.
    expect(
        filesPlanOnDay(
            "Europe/Istanbul",
            {
                revision: 1,
                rows: [
                    regimeRow({
                        first_day: "2026-12-01",
                        licence_kind: "unlicensed",
                        grid_level: "distribution",
                        seller: "incumbent_supplier",
                    }),
                ],
            },
            defaultDisplayUnits,
            DAY,
        ),
    ).toBe(true);
    // Non-Turkey timezone never files a Turkish KGÜP plan.
    expect(
        filesPlanOnDay("Europe/Berlin", licensed, licensed100MwUnits, DAY),
    ).toBe(false);

    // Newest-first rows (as returned by the API) pick the latest row on or before the shown day.
    const newestFirst = [
        regimeRow({
            entry: 2,
            first_day: "2026-11-15",
            state: "planned",
            licence_kind: "licensed",
            grid_level: "transmission",
            seller: "self",
        }),
        regimeRow({
            entry: 1,
            first_day: "2026-01-01",
            state: "current",
            licence_kind: "unlicensed",
            grid_level: "distribution",
            seller: "incumbent_supplier",
        }),
    ];
    expect(regimeInForceOn(newestFirst, "2026-11-14")?.entry).toBe(1);
    expect(regimeInForceOn(newestFirst, "2026-11-15")?.entry).toBe(2);
    expect(
        filesPlanOnDay(
            "Europe/Istanbul",
            { revision: 2, rows: newestFirst },
            unlicensed800KwUnits,
            "2026-11-14",
        ),
    ).toBe(false);
    expect(
        filesPlanOnDay(
            "Europe/Istanbul",
            { revision: 2, rows: newestFirst },
            unlicensed800KwUnits,
            "2026-11-15",
        ),
    ).toBe(true);
});

test("only days still ahead (tomorrow and day+2) can be copied for a plan", () => {
    const base = {
        timezone: "Europe/Istanbul",
        regime: { revision: 1, rows: [regimeRow()] },
        displayUnits: licensed100MwUnits,
        today: "2026-11-14",
    };
    expect(canCopyPlanDay({ ...base, date: "2026-11-13" })).toBe(false);
    expect(canCopyPlanDay({ ...base, date: "2026-11-14" })).toBe(false);
    expect(canCopyPlanDay({ ...base, date: "2026-11-15" })).toBe(true);
    expect(canCopyPlanDay({ ...base, date: "2026-11-16" })).toBe(true);
});

test("copies 24 hourly MWh values from 00:00 to 23:00 with night 0, locale decimal mark and no thousands grouping", () => {
    const result = hourlyResult(
        (hour) => {
            if (hour < 7 || hour > 16) return null; // missing night intervals still become 0
            if (hour === 12) return 1234.5678;
            return hour === 8 ? 2.5 : 0;
        },
        { limit_mw: 2000 },
    );

    const en = buildPlanColumn({
        forecast: { date: DAY, timezone: "Europe/Istanbul" },
        result,
        scenario: null,
        displayUnits: licensed100MwUnits,
        locale: "en",
    });
    const tr = buildPlanColumn({
        forecast: { date: DAY, timezone: "Europe/Istanbul" },
        result,
        scenario: null,
        displayUnits: licensed100MwUnits,
        locale: "tr",
    });

    expect(en.ok).toBe(true);
    expect(tr.ok).toBe(true);
    if (!en.ok || !tr.ok) return;
    expect(en.values).toHaveLength(24);
    expect(en.text.endsWith("\n")).toBe(false);
    expect(en.values.slice(0, 7)).toEqual(["0", "0", "0", "0", "0", "0", "0"]);
    expect(en.values[8]).toBe("2.500");
    expect(en.values[12]).toBe("1234.568");
    expect(en.values.slice(17)).toEqual(["0", "0", "0", "0", "0", "0", "0"]);
    expect(tr.values[8]).toBe("2,500");
    expect(tr.values[12]).toBe("1234,568");
    expect(tr.values[0]).toBe("0");
});

test("sums quarter-hour forecasts into 24 hourly MWh values and converts kWh plants to MWh", () => {
    const result = quarterResult((hour, quarter) => {
        if (hour === 7) return quarter >= 1 ? 0.05 : 0; // pre-sunrise quarter is 0, others sum to 0.150 MWh
        if (hour === 12) return 0.1125; // 4 * 0.1125 = 0.450 MWh (= 450 kWh)
        return 0;
    });

    const column = buildPlanColumn({
        forecast: { date: DAY, timezone: "Europe/Istanbul" },
        result,
        scenario: null,
        displayUnits: unlicensed800KwUnits, // displays kWh (scale 1000, 0 decimals)
        locale: "tr",
    });

    expect(column.ok).toBe(true);
    if (!column.ok) return;
    expect(column.values).toHaveLength(24);
    expect(column.values[0]).toBe("0");
    expect(column.values[7]).toBe("0,150");
    expect(column.values[12]).toBe("0,450");
    expect(column.values[23]).toBe("0");
});

test("applies outages and enforces plant limits without rounding above the limit", () => {
    const normal = hourlyResult(
        (hour) =>
            hour === 10 ? 6 : hour === 11 ? 5.5 : hour === 12 ? 4.1256 : 0,
        { limit_mw: 4.1256 },
    );
    const affected = hourlyResult(
        (hour) =>
            hour === 10 ? 0 : hour === 11 ? 5.5 : hour === 12 ? 4.1256 : 0,
        { limit_mw: 4.1256 },
    );

    const column = buildPlanColumn({
        forecast: { date: DAY, timezone: "Europe/Istanbul" },
        result: normal,
        scenario: {
            status: "planned",
            evaluated_at: "2026-11-14T10:00:00Z",
            incident_revision_ids: [],
            incidents: [],
            result: affected,
        },
        displayUnits: licensed100MwUnits,
        locale: "en",
    });

    expect(column.ok).toBe(true);
    if (!column.ok) return;
    expect(column.values[10]).toBe("0");
    // 5.5 and 4.1256 are both capped and truncated to 4.125 so rounding never exceeds 4.1256 MW.
    expect(column.values[11]).toBe("4.125");
    expect(column.values[12]).toBe("4.125");

    // Configuration fallback applies export_limit_mw only for net_export and handles IEEE-754 decimals cleanly.
    const configCapped = hourlyResult((hour) => (hour === 12 ? 0.5 : 0), {
        limit_mw: null,
        configuration: {
            id: 1,
            revision: 1,
            dc_capacity_mw: 1,
            inverter_capacity_mw: 0.4,
            export_limit_mw: 0.2906,
            measurement_basis: "net_export",
        },
    });
    const netExport = buildPlanColumn({
        forecast: { date: DAY, timezone: "Europe/Istanbul" },
        result: configCapped,
        scenario: null,
        displayUnits: licensed100MwUnits,
        locale: "en",
    });
    expect(netExport.ok && netExport.values[12]).toBe("0.290");

    const acMetered = buildPlanColumn({
        forecast: { date: DAY, timezone: "Europe/Istanbul" },
        result: {
            ...configCapped,
            configuration: {
                ...configCapped.configuration!,
                measurement_basis: "ac_generation",
            },
        },
        scenario: null,
        displayUnits: licensed100MwUnits,
        locale: "en",
    });
    expect(acMetered.ok && acMetered.values[12]).toBe("0.400");
});

test("refuses to copy when any daylight hour or quarter is missing, unknown-impact, or daylight windows are empty", () => {
    const missingDaylight = hourlyResult((hour) => (hour === 12 ? null : 1));
    expect(
        buildPlanColumn({
            forecast: { date: DAY, timezone: "Europe/Istanbul" },
            result: missingDaylight,
            scenario: null,
            displayUnits: licensed100MwUnits,
            locale: "en",
        }),
    ).toEqual({ ok: false, reason: "missing_hours" });

    const missingQuarter = quarterResult((hour, quarter) =>
        hour === 12 && quarter === 2 ? null : 0.25,
    );
    expect(
        buildPlanColumn({
            forecast: { date: DAY, timezone: "Europe/Istanbul" },
            result: missingQuarter,
            scenario: null,
            displayUnits: licensed100MwUnits,
            locale: "en",
        }),
    ).toEqual({ ok: false, reason: "missing_hours" });

    const normal = hourlyResult((hour) => (hour >= 8 && hour <= 15 ? 2 : 0));
    const unknownOutage = hourlyResult((hour) =>
        hour === 11 ? null : hour >= 8 && hour <= 15 ? 2 : 0,
    );
    expect(
        buildPlanColumn({
            forecast: { date: DAY, timezone: "Europe/Istanbul" },
            result: normal,
            scenario: {
                status: "unknown_impact",
                evaluated_at: "2026-11-14T10:00:00Z",
                incident_revision_ids: [],
                incidents: [],
                result: unknownOutage,
            },
            displayUnits: licensed100MwUnits,
            locale: "en",
        }),
    ).toEqual({ ok: false, reason: "missing_hours" });

    // Empty daylight.windows with non-polar status must not silently turn missing hours into 24 zeros.
    const emptyWindows = hourlyResult(() => null, {
        daylight: { status: "normal", windows: [] },
    });
    expect(
        buildPlanColumn({
            forecast: { date: DAY, timezone: "Europe/Istanbul" },
            result: emptyWindows,
            scenario: null,
            displayUnits: licensed100MwUnits,
            locale: "en",
        }),
    ).toEqual({ ok: false, reason: "missing_hours" });

    // Polar night genuinely has 24 zero hours.
    const polarNight = hourlyResult(() => null, {
        daylight: { status: "polar_night", windows: [] },
    });
    const polar = buildPlanColumn({
        forecast: { date: DAY, timezone: "Europe/Istanbul" },
        result: polarNight,
        scenario: null,
        displayUnits: licensed100MwUnits,
        locale: "en",
    });
    expect(polar.ok).toBe(true);
    if (polar.ok) expect(polar.values).toEqual(Array(24).fill("0"));

    // Non-finite or negative values fail instead of copying garbage.
    const nanHour = hourlyResult((hour) => (hour === 10 ? Number.NaN : 0));
    expect(
        buildPlanColumn({
            forecast: { date: DAY, timezone: "Europe/Istanbul" },
            result: nanHour,
            scenario: null,
            displayUnits: licensed100MwUnits,
            locale: "en",
        }),
    ).toEqual({ ok: false, reason: "missing_hours" });
});

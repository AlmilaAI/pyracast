import type { components } from "../src/lib/schema";
import { expect, test } from "./support/test";
import { defaultRowLayout } from "./support/workspace";

type Row = components["schemas"]["CapacityRowOutput"];

test("dated capacity determines the previous period, values and effects of deleting a row", async () => {
    const { capacityEnd, capacityOn, canDeleteCapacity, capacityDeleteResult } =
        await import("../src/features/plant/workspace/capacity-rows");
    const past: Row = {
        ...defaultRowLayout,
        entry: 1,
        first_day: "2025-10-23",
        export_limit_mw: 93.01,
        dc_capacity_mw: 121.08,
        inverter_station_count: null,
        state: "past",
    };
    const current: Row = {
        ...defaultRowLayout,
        entry: 2,
        first_day: "2026-03-08",
        export_limit_mw: 100,
        dc_capacity_mw: 130.48,
        inverter_station_count: null,
        state: "current",
    };
    const planned: Row = {
        ...past,
        entry: 3,
        first_day: "2026-12-11",
        state: "planned",
    };
    const rows = [current, past];
    expect(capacityEnd(rows, past)).toBe("2026-03-07");
    expect(capacityOn(rows, "2025-11-01")).toEqual(past);
    expect(capacityOn(rows, "2025-10-01")).toBeUndefined();
    expect(canDeleteCapacity([current], current)).toBe(false);
    expect(canDeleteCapacity([planned, current], current)).toBe(false);
    expect(canDeleteCapacity(rows, current)).toBe(true);
    expect(canDeleteCapacity([planned, current], planned)).toBe(true);
    expect(capacityDeleteResult(rows, current)).toEqual({
        kind: "continues",
        firstDay: "2026-03-08",
        exportLimit: 93.01,
        panelCapacity: 121.08,
        stations: null,
    });
    expect(capacityDeleteResult(rows, past)).toEqual({
        kind: "gap",
        firstDay: "2025-10-23",
        lastDay: "2026-03-07",
    });
    expect(
        capacityDeleteResult([planned, current, past], current),
    ).toMatchObject({
        kind: "continues",
        mergedDay: "2026-12-11",
    });
});

test("a delete keeps its result only while the row and both neighbours stay as shown", async () => {
    const { sameDeletion } =
        await import("../src/features/plant/workspace/capacity-rows");
    const row = (
        entry: number,
        first_day: string,
        export_limit_mw = 90,
    ): Row => ({
        ...defaultRowLayout,
        entry,
        first_day,
        export_limit_mw,
        dc_capacity_mw: 121.08,
        inverter_station_count: null,
        state: "past" as const,
    });
    const shown = [
        row(4, "2027-01-01"),
        row(3, "2026-03-08"),
        row(2, "2025-11-01"),
        row(1, "2025-10-23"),
    ];
    const target = shown[1]!;
    const same = (rows: Row[]) =>
        sameDeletion(
            shown,
            target,
            rows,
            rows.find(({ entry }) => entry === 3)!,
        );
    expect(same(shown.map((each) => ({ ...each })))).toBe(true);
    expect(same([shown[0]!, target, shown[2]!, row(1, "2025-10-23", 95)])).toBe(
        true,
    );
    expect(same([shown[0]!, target, row(2, "2025-11-01", 95), shown[3]!])).toBe(
        false,
    );
    expect(same([row(4, "2027-01-01", 95), target, shown[2]!, shown[3]!])).toBe(
        false,
    );
    expect(
        same([shown[0]!, row(3, "2026-03-08", 95), shown[2]!, shown[3]!]),
    ).toBe(false);
    expect(same([target, shown[2]!, shown[3]!])).toBe(false);
});

test("a station count is a whole number from 1 to 100 or not declared, and is one of a row's values", async () => {
    const { stationCount, sameCapacity, capacityDeleteResult, sameDeletion } =
        await import("../src/features/plant/workspace/capacity-rows");
    expect(stationCount("")).toBeNull();
    expect(stationCount(" ")).toBeNull();
    expect(stationCount("1")).toBe(1);
    expect(stationCount(" 28 ")).toBe(28);
    expect(stationCount("100")).toBe(100);
    for (const text of ["0", "101", "2.5", "2,5", "-1", "1e1", "text"])
        expect(stationCount(text)).toBeUndefined();
    const row = (
        entry: number,
        first_day: string,
        inverter_station_count: number | null,
    ): Row => ({
        ...defaultRowLayout,
        entry,
        first_day,
        export_limit_mw: 100,
        dc_capacity_mw: 130.48,
        inverter_station_count,
        state: "past",
    });
    expect(
        sameCapacity(row(2, "2026-03-08", null), row(2, "2026-03-08", 28)),
    ).toBe(false);
    expect(
        sameCapacity(row(2, "2026-03-08", 28), row(2, "2026-03-08", 28)),
    ).toBe(true);
    const deleted = row(2, "2026-03-08", 20);
    expect(
        capacityDeleteResult(
            [row(3, "2026-12-11", 28), deleted, row(1, "2025-10-23", null)],
            deleted,
        ),
    ).not.toHaveProperty("mergedDay");
    expect(
        capacityDeleteResult(
            [row(3, "2026-12-11", 28), deleted, row(1, "2025-10-23", 28)],
            deleted,
        ),
    ).toMatchObject({ stations: 28, mergedDay: "2026-12-11" });
    const target = row(2, "2026-03-08", 28);
    const shown = [target, row(1, "2025-10-23", 20)];
    const polled = (count: number | null) => [
        target,
        row(1, "2025-10-23", count),
    ];
    expect(sameDeletion(shown, target, polled(20), target)).toBe(true);
    expect(sameDeletion(shown, target, polled(null), target)).toBe(false);
});

test("stationsHoldAc reports true only when a row has a station with AC capacity", async () => {
    const { stationsHoldAc } =
        await import("../src/features/plant/workspace/capacity-rows");
    const makeRow = (stations: Row["stations"]): Row => ({
        ...defaultRowLayout,
        entry: 1,
        first_day: "2026-03-08",
        export_limit_mw: 100,
        dc_capacity_mw: 130.48,
        inverter_station_count: stations.length || null,
        stations,
        state: "current",
    });
    expect(stationsHoldAc(undefined)).toBe(false);
    expect(stationsHoldAc(makeRow([]))).toBe(false);
    expect(
        stationsHoldAc(
            makeRow([
                {
                    number: 1,
                    name: "Station A",
                    ac_capacity_mw: null,
                    inverter_make: "SMA",
                    field_sources: {},
                },
            ]),
        ),
    ).toBe(false);
    expect(
        stationsHoldAc(
            makeRow([
                {
                    number: 1,
                    name: "Station A",
                    ac_capacity_mw: 1.5,
                    inverter_make: "SMA",
                    field_sources: {},
                },
            ]),
        ),
    ).toBe(true);
});

test("layout and inverter capacity changes count as different row values", async () => {
    const { sameCapacity, capacityDeleteResult, sameDeletion } =
        await import("../src/features/plant/workspace/capacity-rows");
    const makeRow = (
        entry: number,
        first_day: string,
        overrides: Partial<Row> = {},
    ): Row => ({
        ...defaultRowLayout,
        entry,
        first_day,
        export_limit_mw: 100,
        dc_capacity_mw: 130.48,
        inverter_station_count: 1,
        inverter_capacity_mw: 100,
        stations: [
            {
                number: 1,
                name: "Inv A",
                ac_capacity_mw: 100,
                inverter_make: "SMA",
                field_sources: {},
            },
        ],
        field_sources: {
            export_limit_mw: "assumed",
            dc_capacity_mw: "derived",
        },
        state: "past",
        ...overrides,
    });

    const base = makeRow(1, "2025-10-23");
    const reorderedSources = makeRow(1, "2025-10-23", {
        field_sources: {
            dc_capacity_mw: "derived",
            export_limit_mw: "assumed",
        },
    });
    expect(sameCapacity(base, reorderedSources)).toBe(true);

    const diffs: Partial<Row>[] = [
        { inverter_capacity_mw: 110 },
        { arrays: [{ ...defaultRowLayout.arrays[0]!, tilt: 20 }] },
        {
            stations: [
                {
                    number: 1,
                    name: "Inv B",
                    ac_capacity_mw: 100,
                    inverter_make: "SMA",
                    field_sources: {},
                },
            ],
        },
        { stations: [] },
        { storage: { ...defaultRowLayout.storage, present: true } },
        {
            other_generation: {
                ...defaultRowLayout.other_generation,
                present: true,
                kind: "Wind",
            },
        },
        { field_sources: { export_limit_mw: "assumed" } },
        {
            field_sources: {
                export_limit_mw: "assumed",
                inverter_capacity_mw: "derived",
            },
        },
        {
            field_sources: {
                export_limit_mw: "derived",
                dc_capacity_mw: "derived",
            },
        },
    ];

    const middle = makeRow(2, "2026-03-08", { dc_capacity_mw: 140 });
    for (const diff of diffs) {
        expect(sameCapacity(base, makeRow(1, "2025-10-23", diff))).toBe(false);
        const next = makeRow(3, "2026-12-11", diff);
        expect(
            capacityDeleteResult([next, middle, base], middle),
        ).not.toHaveProperty("mergedDay");
        expect(
            sameDeletion(
                [makeRow(3, "2026-12-11"), middle, base],
                middle,
                [next, middle, base],
                middle,
            ),
        ).toBe(false);
    }
});
// trial

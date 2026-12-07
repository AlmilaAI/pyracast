import type { components } from "../src/lib/schema";
import { expect, test } from "./support/test";

type Row = components["schemas"]["CapacityRowOutput"];

test("dated capacity determines the previous period, values and effects of deleting a row", async () => {
    const { capacityEnd, capacityOn, canDeleteCapacity, capacityDeleteResult } =
        await import("../src/features/plant/workspace/capacity-rows");
    const past: Row = {
        entry: 1,
        first_day: "2025-10-23",
        export_limit_mw: 93.01,
        dc_capacity_mw: 121.08,
        state: "past",
    };
    const current: Row = {
        entry: 2,
        first_day: "2026-03-08",
        export_limit_mw: 100,
        dc_capacity_mw: 130.48,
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
    const row = (entry: number, first_day: string, export_limit_mw = 90) => ({
        entry,
        first_day,
        export_limit_mw,
        dc_capacity_mw: 121.08,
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

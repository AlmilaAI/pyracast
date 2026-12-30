import { test, expect } from "./support/test";
import { pricedDay } from "../src/features/public-site/hour-cost";
import { readBundle } from "../src/lib/content/store";

test("December prices and a winter plan reproduce the two hourly settlements", () => {
    const { rules } = readBundle().ruleData;
    const day = pricedDay(rules)!;
    expect(day.date).toBe("2026-12-10");
    expect(day.columns.map((row) => row.soldMwh)).toEqual([
        3.51, 4.15, 4, 3.84, 3.91, 4.12, 4.02, 2.05,
    ]);
    const at = (hour: number) =>
        day.columns.find((row) => row.hour === hour)!.costs;
    // 3200 × 1.06 − 2967, plus (1 − 3.91 × .08) × 3200 × .05.
    expect(at(13).short).toEqual({ change: -1, loss: 425, charge: 109.952 });
    // 4497.20 × 1.06 − 3490.33, plus (1 − 2.05 × .08) × 4497.20 × .05.
    expect(at(16).short).toEqual({
        change: -1,
        loss: 1276.702,
        charge: 187.98296,
    });
    expect(at(13).extra).toEqual({ change: 1, loss: 89.01, charge: 109.952 });
    expect(at(16).extra).toEqual({
        change: 1,
        loss: 104.7099,
        charge: 187.98296,
    });
    // The first hour of the fault is past its KGÜP gate.
    for (const {
        hour,
        costs: { fault, revised },
    } of day.columns) {
        expect(revised).toEqual(hour === 11 ? fault : { ...fault, charge: 0 });
    }
    expect(at(12).fault.charge).toBeGreaterThan(0);
    expect(at(14).fault.charge).toBe(0);
    expect(pricedDay({})).toBeNull();
    const withoutImbalance = { ...rules };
    delete withoutImbalance["imbalance.k.deficit"];
    expect(pricedDay(withoutImbalance)).toBeNull();
});

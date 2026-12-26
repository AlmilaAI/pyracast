import type { PricedDay } from "./hour-cost";

export type Scenario = keyof PricedDay["columns"][number]["costs"];

export function comparison(day: PricedDay, scenario: Scenario) {
    const rows = day.columns.map(({ hour, soldMwh, costs }) => {
        const { change, loss, charge } = costs[scenario];
        return { hour, soldMwh, change, loss, charge, total: loss + charge };
    });
    if (scenario === "short" || scenario === "extra") {
        return {
            rows,
            pair: true as const,
            noon: rows.find((row) => row.hour === 13)!.total,
            afternoon: rows.find((row) => row.hour === 16)!.total,
        };
    }
    return {
        rows,
        pair: false as const,
        loss: rows.reduce((sum, row) => sum + row.loss, 0),
        charge: rows.reduce((sum, row) => sum + row.charge, 0),
    };
}

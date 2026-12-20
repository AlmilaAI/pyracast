import { expect, test } from "@playwright/test";
import type { Plant } from "../src/lib/api";
import { latestPlant } from "../src/features/plant/workspace/latest-plant";
import {
    licensed100MwUnits,
    unlicensed30KwUnits,
    unlicensed800KwUnits,
} from "./support/workspace";

const plant = (parameters_revision: number, fields: Partial<Plant> = {}) =>
    ({
        id: 21,
        name: "East array",
        current_configuration: null,
        parameters: null,
        parameters_revision,
        forecast_interval_minutes: 60,
        capacity: { revision: 1, rows: [] },
        regime: null,
        display_units: licensed100MwUnits,
        ...fields,
    }) as Plant;

test("without a saved answer the server plant is shown", () => {
    const server = plant(1);
    expect(latestPlant(server)).toBe(server);
});

test("a saved answer stands until the server reaches its revision", () => {
    const saved = plant(2, { name: "West array" });
    expect(latestPlant(plant(1), saved)).toBe(saved);
    const caught = plant(2);
    expect(latestPlant(caught, saved)).toBe(caught);
    const newer = plant(3);
    expect(latestPlant(newer, saved)).toBe(newer);
});

test("technical details and capacity each use their latest revision", () => {
    const details = plant(2, { name: "West array" });
    const savedCapacity = {
        revision: 3,
        rows: [
            {
                entry: 1,
                first_day: "2025-10-01",
                state: "current",
                dc_capacity_mw: 5,
                export_limit_mw: 4,
            },
        ],
    } as Plant["capacity"];
    const dated = plant(1, { capacity: savedCapacity });
    expect(latestPlant(details, dated)).toEqual({
        ...details,
        capacity: savedCapacity,
    });
    expect(latestPlant(dated, details)).toEqual({
        ...details,
        capacity: savedCapacity,
    });
});

test("latestPlant preserves display_units from a newer regime or capacity revision", () => {
    const serverLicensed = plant(2, {
        regime: { revision: 1, rows: [] } as unknown as Plant["regime"],
        display_units: licensed100MwUnits,
    });
    const savedUnlicensedNewerRegime = plant(1, {
        regime: { revision: 2, rows: [] } as unknown as Plant["regime"],
        display_units: unlicensed800KwUnits,
    });
    expect(
        latestPlant(serverLicensed, savedUnlicensedNewerRegime).display_units,
    ).toEqual(unlicensed800KwUnits);

    const server800Kw = plant(2, {
        capacity: { revision: 2, rows: [] },
        display_units: unlicensed800KwUnits,
    });
    const saved30KwNewerCapacity = plant(1, {
        capacity: { revision: 3, rows: [] },
        display_units: unlicensed30KwUnits,
    });
    expect(
        latestPlant(server800Kw, saved30KwNewerCapacity).display_units,
    ).toEqual(unlicensed30KwUnits);
});

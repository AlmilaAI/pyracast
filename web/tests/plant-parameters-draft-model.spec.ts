import { reasonFor } from "./support/workspace";
import { expect, test } from "@playwright/test";
import type { Plant } from "../src/lib/api";
import {
    conflictDraft,
    loadedDraft,
    type Draft,
    type Values,
} from "../src/features/plant/workspace/parameters-draft";

const parameters = {
    inverter_capacity_mw: 4,
    measurement_basis: "net_export",
    mounting_type: "fixed",
    forecast_reasons: [reasonFor("undeclared_array_direction", "2025-10-01")],
    production_start: "2025-10-01",
} satisfies NonNullable<Plant["parameters"]>;

type Parameters = NonNullable<Plant["parameters"]>;

function server(
    revision: number,
    changes: Partial<Parameters> = {},
    name = "East array",
) {
    const declared: Parameters = { ...parameters, ...changes };
    const plant = {
        id: 21,
        name,
        current_configuration: null,
        parameters: declared,
        parameters_revision: revision,
        forecast_interval_minutes: 60,
    } as Plant;
    return [plant, declared] as const;
}

const typed = (draft: Draft, changes: Partial<Values>): Values => ({
    ...draft.values,
    ...changes,
});

const opened = () => loadedDraft(...server(1), 0);

test("conflicts in a row keep every edit the person made", () => {
    const first = conflictDraft(
        opened(),
        typed(opened(), { mounting_type: "tracking" }),
        ...server(2, { production_start: "2025-10-02" }),
    );
    expect(first.base).toBe(2);
    expect(first.values).toMatchObject({
        production_start: "2025-10-02",
        mounting_type: "tracking",
    });

    const second = conflictDraft(
        first,
        typed(first, {}),
        ...server(3, { production_start: "2025-10-04" }),
    );
    expect(second.base).toBe(3);
    expect(second.values).toMatchObject({
        production_start: "2025-10-04",
        mounting_type: "tracking",
    });

    const third = conflictDraft(
        second,
        typed(second, { name: "West array" }),
        ...server(4, {
            production_start: "2025-10-04",
            inverter_capacity_mw: 3,
        }),
    );
    expect(third.key).toBe(3);
    expect(third.values).toMatchObject({
        name: "West array",
        production_start: "2025-10-04",
        inverter_capacity_mw: 3,
        mounting_type: "tracking",
    });
    expect(third.conflict).toMatchObject({
        changed: ["production_start", "inverter_capacity_mw"],
        contested: [],
    });
    expect(third.conflict?.before.production_start).toBe("2025-10-01");
    expect(third.conflict?.current.production_start).toBe("2025-10-04");
});

test("a field both sides changed keeps the typed value and names the server's", () => {
    const next = conflictDraft(
        opened(),
        typed(opened(), { production_start: "2025-10-03" }),
        ...server(2, { production_start: "2025-10-02" }),
    );
    expect(next.values.production_start).toBe("2025-10-03");
    expect(next.conflict).toMatchObject({
        changed: ["production_start"],
        contested: ["production_start"],
    });
    expect(next.conflict?.current.production_start).toBe("2025-10-02");
    expect(next.conflict?.typed.production_start).toBe("2025-10-03");

    const again = conflictDraft(
        next,
        typed(next, {}),
        ...server(3, {
            production_start: "2025-10-02",
            mounting_type: "tracking",
        }),
    );
    expect(again.values).toMatchObject({
        production_start: "2025-10-03",
        mounting_type: "tracking",
    });
    expect(again.conflict?.contested).toEqual(["production_start"]);
});

test("a save or a reload clears the conflict", () => {
    const conflicted = conflictDraft(
        opened(),
        typed(opened(), { production_start: "2025-10-03" }),
        ...server(2, { production_start: "2025-10-02" }),
    );
    expect(conflicted.edited).toBe(true);
    const saved = loadedDraft(
        ...server(3, { production_start: "2025-10-03" }),
        2,
    );
    expect(saved).toMatchObject({ base: 3, edited: false, conflict: null });
});

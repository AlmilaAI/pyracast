import type { components } from "../../src/lib/schema";

type Interval = components["schemas"]["ProductionIntervalOutput"];

export function nativeProductionHistory(
    date: string,
    timezone: string,
    rows: (Pick<Interval, "starts_at" | "ends_at"> & Partial<Interval>)[],
): components["schemas"]["ProductionHistoryOutput"] {
    const intervals: Interval[] = rows.map((row) => ({
        observation: null,
        other_basis_observations: [],
        revision_id: null,
        effective: null,
        revert_effective: null,
        provider_originals: [],
        can_edit: true,
        can_propose: false,
        can_propose_revert: false,
        proposal_unavailable_reason: null,
        can_revert: false,
        edit_unavailable_reason: null,
        pending_request_id: null,
        ...row,
    }));
    return {
        plant_id: 21,
        configuration_id: 31,
        timezone,
        start_date: date,
        end_date: date,
        resolution_minutes: 60,
        native_intervals: true,
        days: [
            {
                date,
                daylight_windows: [
                    {
                        starts_at: `${date}T06:00:00Z`,
                        ends_at: `${date}T16:00:00Z`,
                    },
                ],
                total_mwh: intervals.some((row) => row.effective === null)
                    ? null
                    : intervals.reduce(
                          (total, row) => total + row.effective!.energy_mwh,
                          0,
                      ),
                complete: intervals.every((row) => row.effective !== null),
            },
        ],
        intervals,
    };
}

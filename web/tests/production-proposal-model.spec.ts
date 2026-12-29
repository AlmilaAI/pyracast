import { expect, test } from "@playwright/test";
import { ApiError } from "../src/lib/api/errors";
import {
    fitsDecimals,
    type Interval,
} from "../src/features/production/history/model";
import {
    batchPreviewOutcomes,
    batchPreviewSignature,
    canStage,
    changedSinceStaged,
    effectiveRevertFor,
    fieldRefusals,
    needsBatchPreview,
    previewChanges,
    proposalChanges,
    proposalUnit,
    refusals,
    stageChange,
    unstageChange,
    unstageChanges,
    type BatchPreview,
    type StagedChange,
} from "../src/features/production/history/proposal";

function row(hour: number, fields: Partial<Interval> = {}): Interval {
    const starts_at = `2026-11-09T${String(hour).padStart(2, "0")}:00:00Z`;
    const ends_at = `2026-11-09T${String(hour + 1).padStart(2, "0")}:00:00Z`;
    return {
        starts_at,
        ends_at,
        observation: null,
        other_basis_observations: [],
        revision_id: null,
        effective: null,
        revert_effective: null,
        provider_originals: [],
        can_edit: false,
        can_revert: false,
        edit_unavailable_reason: "workspace_readonly",
        can_propose: true,
        can_propose_revert: false,
        proposal_unavailable_reason: null,
        pending_request_id: null,
        ...fields,
    };
}

function staged(hour: number, fields: Partial<StagedChange> = {}) {
    const interval = row(hour);
    return {
        key: `${interval.starts_at}/${interval.ends_at}`,
        starts_at: interval.starts_at,
        ends_at: interval.ends_at,
        expectedRevision: null,
        action: "set",
        energy: hour / 10,
        quality: "valid",
        ...fields,
    } as StagedChange;
}

test("staging keeps one change per interval in time order", () => {
    const nine = staged(9);
    const eight = staged(8);
    const items = stageChange(stageChange([], nine), eight);
    expect(items.map((item) => item.key)).toEqual([eight.key, nine.key]);

    const corrected = staged(9, { energy: 2 });
    expect(stageChange(items, corrected)).toEqual([eight, corrected]);
    expect(unstageChange(items, eight.key)).toEqual([nine]);
    expect(unstageChanges(items, new Set([eight.key, nine.key]))).toEqual([]);
});

test("a staged change becomes a change row of one request", () => {
    const items = [
        staged(8, { expectedRevision: 4, energy: 0.75, quality: "outage" }),
        staged(9, {
            action: "revert",
            expectedRevision: 5,
            revertEffective: { intervals: [], token: "v1:single" },
        }),
    ];
    const preview: BatchPreview = {
        status: "ready",
        signature: batchPreviewSignature(items),
        outcomes: {
            [items[1]!.key]: { intervals: [], token: "v1:batch-empty" },
        },
    };
    expect(needsBatchPreview(items)).toBe(true);
    expect(needsBatchPreview([items[1]!])).toBe(false);
    expect(needsBatchPreview([items[0]!, staged(10)])).toBe(false);
    expect(previewChanges(items)).toEqual([
        {
            starts_at: "2026-11-09T08:00:00Z",
            ends_at: "2026-11-09T09:00:00Z",
            expected_revision_id: 4,
            action: "set",
            energy: 0.75,
            quality: "outage",
            source: "operator",
        },
        {
            starts_at: "2026-11-09T09:00:00Z",
            ends_at: "2026-11-09T10:00:00Z",
            expected_revision_id: 5,
            action: "revert",
            quality: "valid",
            source: "operator",
        },
    ]);
    expect(proposalChanges(items, preview)).toEqual([
        {
            starts_at: "2026-11-09T08:00:00Z",
            ends_at: "2026-11-09T09:00:00Z",
            expected_revision_id: 4,
            action: "set",
            energy: 0.75,
            quality: "outage",
            source: "operator",
        },
        {
            starts_at: "2026-11-09T09:00:00Z",
            ends_at: "2026-11-09T10:00:00Z",
            expected_revision_id: 5,
            action: "revert",
            quality: "valid",
            source: "operator",
            expected_revert_token: "v1:batch-empty",
        },
    ]);
    const restoredHour = {
        intervals: [
            {
                starts_at: "2026-11-09T09:00:00Z",
                ends_at: "2026-11-09T10:00:00Z",
                energy_mwh: 5,
                quality: "valid" as const,
                source_kind: "meter" as const,
                provisional: false,
            },
        ],
        token: "v1:meter-5",
    };
    const matched = batchPreviewOutcomes(items, [
        {
            starts_at: "2026-11-09T12:00:00+03:00",
            ends_at: "2026-11-09T13:00:00+03:00",
            revert_effective: restoredHour,
        },
    ]);
    expect(
        effectiveRevertFor(
            items[1] as Extract<StagedChange, { action: "revert" }>,
            items,
            {
                status: "ready",
                signature: batchPreviewSignature(items),
                outcomes: matched,
            },
        ),
    ).toEqual(restoredHour);
    expect(proposalChanges([items[1]!])).toEqual([
        {
            starts_at: "2026-11-09T09:00:00Z",
            ends_at: "2026-11-09T10:00:00Z",
            expected_revision_id: 5,
            action: "revert",
            quality: "valid",
            source: "operator",
            expected_revert_token: "v1:single",
        },
    ]);
});

test("a staged change whose interval moved on since staging is named", () => {
    const provisional3 = {
        intervals: [
            {
                starts_at: "2026-11-09T13:00:00Z",
                ends_at: "2026-11-09T14:00:00Z",
                energy_mwh: 3,
                quality: "valid" as const,
                source_kind: "meter" as const,
                provisional: true,
            },
        ],
        token: "v1:provisional-3",
    };
    const settled4 = {
        intervals: [
            {
                starts_at: "2026-11-09T13:00:00Z",
                ends_at: "2026-11-09T14:00:00Z",
                energy_mwh: 4,
                quality: "valid" as const,
                source_kind: "meter" as const,
                provisional: false,
            },
        ],
        token: "v1:settled-4",
    };
    const items = [
        staged(8),
        staged(9, { expectedRevision: 3 }),
        staged(10, {
            action: "revert",
            expectedRevision: 6,
            revertEffective: { intervals: [], token: "v1:empty" },
        }),
        staged(11),
        staged(12),
        staged(13, {
            action: "revert",
            expectedRevision: 8,
            revertEffective: provisional3,
        }),
    ];
    const rows = [
        row(8),
        row(9, { revision_id: 4 }),
        row(10, { revision_id: 6, can_propose_revert: false }),
        row(11, { can_propose: false }),
        row(13, {
            revision_id: 8,
            can_propose_revert: true,
            revert_effective: settled4,
        }),
    ];
    expect([...changedSinceStaged(items, rows)]).toEqual([
        items[1]!.key,
        items[2]!.key,
        items[3]!.key,
        items[4]!.key,
        items[5]!.key,
    ]);
    expect(
        changedSinceStaged(
            [
                staged(13, {
                    action: "revert",
                    expectedRevision: 8,
                    revertEffective: settled4,
                }),
            ],
            [
                row(13, {
                    revision_id: 8,
                    can_propose_revert: true,
                    revert_effective: settled4,
                }),
            ],
        ).size,
    ).toBe(0);
});

test("a refusal naming an item by its position names that staged change by its key", () => {
    const items = [staged(8), staged(9), staged(10)];
    const refusal = new ApiError("Invalid", {
        status: 400,
        code: "invalid_request",
        fields: {
            "changes.2.energy": "Too large.",
            "changes.2.quality": "Unknown.",
            "changes.9": "Gone",
            reason: "",
        },
    });
    expect(refusals(refusal, items)).toEqual([
        { key: items[2]!.key, message: "Too large. Unknown." },
    ]);
    expect(
        refusals(
            new ApiError("Full", {
                status: 409,
                code: "pending_request_limit",
            }),
            items,
        ),
    ).toEqual([]);
    expect(refusals(new Error("offline"), items)).toEqual([]);
});

test("an interval holding the member's own pending request cannot be staged", () => {
    expect(canStage(row(8))).toBe(true);
    expect(canStage(row(8, { pending_request_id: 7 }))).toBe(false);
    expect(canStage(row(8, { can_propose_revert: true }), "revert")).toBe(true);
    expect(
        canStage(
            row(8, { can_propose_revert: true, pending_request_id: 7 }),
            "revert",
        ),
    ).toBe(false);
    expect([
        ...changedSinceStaged(
            [staged(8), staged(9)],
            [row(8, { pending_request_id: 7 }), row(9)],
        ),
    ]).toEqual([staged(8).key]);
});

test("a refused reason and a refusal of the whole request are told apart from the items", () => {
    expect(
        fieldRefusals(
            new ApiError("Invalid", {
                status: 400,
                code: "invalid_request",
                fields: {
                    "changes.0.energy": "Too large.",
                    "changes.3": "Gone",
                    reason: "This field may not be blank.",
                    changes: "Send 1 to 100 values in one change request.",
                    unit: "",
                },
            }),
        ),
    ).toEqual({
        reason: "This field may not be blank.",
        general: ["Send 1 to 100 values in one change request."],
    });
    expect(fieldRefusals(new Error("offline"))).toEqual({ general: [] });
});

test("proposalUnit switches to MWh when any staged item preserves untouched MWh energy and converts typed kWh rows", () => {
    const exactEnergy = 0.0010049999999999998;
    const preserved: StagedChange = {
        key: staged(8).key,
        starts_at: staged(8).starts_at,
        ends_at: staged(8).ends_at,
        expectedRevision: 10,
        action: "set",
        preservedEnergyMwh: exactEnergy,
        quality: "curtailed",
    };
    const typedKwh = staged(9, {
        expectedRevision: 11,
        energy: 24.45,
        quality: "valid",
    });

    expect(proposalUnit([typedKwh], "kWh")).toBe("kWh");
    expect(proposalUnit([preserved], "kWh")).toBe("MWh");
    expect(proposalUnit([preserved, typedKwh], "kWh")).toBe("MWh");

    expect(previewChanges([preserved, typedKwh], "kWh")).toEqual([
        {
            starts_at: preserved.starts_at,
            ends_at: preserved.ends_at,
            expected_revision_id: 10,
            action: "set",
            energy: exactEnergy,
            quality: "curtailed",
            source: "operator",
        },
        {
            starts_at: typedKwh.starts_at,
            ends_at: typedKwh.ends_at,
            expected_revision_id: 11,
            action: "set",
            energy: 0.02445,
            quality: "valid",
            source: "operator",
        },
    ]);
    expect(
        proposalChanges([preserved, typedKwh], { status: "idle" }, "kWh"),
    ).toEqual(previewChanges([preserved, typedKwh], "kWh"));
    expect(proposalChanges([preserved, typedKwh], undefined, "kWh")).toEqual(
        previewChanges([preserved, typedKwh], "kWh"),
    );
    expect(batchPreviewSignature([preserved, typedKwh], "kWh")).not.toBe(
        batchPreviewSignature(
            [
                staged(8, {
                    expectedRevision: 10,
                    energy: 1,
                    quality: "curtailed",
                }),
                typedKwh,
            ],
            "kWh",
        ),
    );
});

test("fitsDecimals strips trailing zeros in linear time", () => {
    expect(fitsDecimals("1.500", 1)).toBe(true);
    expect(fitsDecimals("1,500", 1)).toBe(true);
    expect(fitsDecimals("1.000", 0)).toBe(true);
    expect(fitsDecimals("  ,050 \r\n", 2)).toBe(true);
    expect(fitsDecimals("1.250", 1)).toBe(false);
    expect(fitsDecimals("42", 0)).toBe(true);
    expect(fitsDecimals("", 0)).toBe(true);
    expect(fitsDecimals("not-a-number", 0)).toBe(true);

    const adversarial = `0.${"0".repeat(100_000)}1`;
    const allZeros = `0.${"0".repeat(100_000)}`;
    const started = performance.now();
    expect(fitsDecimals(adversarial, 1)).toBe(false);
    expect(fitsDecimals(allZeros, 0)).toBe(true);
    expect(performance.now() - started).toBeLessThan(2000);
});

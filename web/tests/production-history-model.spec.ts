import { expect, test } from "@playwright/test";
import { ApiError } from "../src/lib/api/errors";
import { revertOutcome } from "../src/lib/production";
import {
    daylightGroups,
    energyValue,
    groupIntervals,
    hourTotalMwh,
    intervalKey,
    isQuarterInterval,
    mostFrequentReason,
    revertibleHourGroup,
    sameInterval,
    sharedMark,
    sourceMark,
    saveFailure,
    shiftDay,
    type Interval,
} from "../src/features/production/history/model";

const provider = (starts_at: string, ends_at: string, energy_mwh: number) => ({
    starts_at,
    ends_at,
    energy_mwh,
    quality: "valid",
    source_kind: "settlement_injection",
    provisional: false,
});

function row(hour: number, fields: Partial<Interval> = {}): Interval {
    const starts_at = `2026-11-09T${String(hour).padStart(2, "0")}:00:00Z`;
    const ends_at = `2026-11-09T${String(hour + 1).padStart(2, "0")}:00:00Z`;
    return {
        starts_at,
        ends_at,
        observation: null,
        other_basis_observations: [],
        revision_id: hour,
        effective: null,
        revert_effective: null,
        provider_originals: [],
        can_edit: true,
        can_revert: false,
        edit_unavailable_reason: null,
        can_propose: false,
        can_propose_revert: false,
        proposal_unavailable_reason: null,
        pending_request_id: null,
        ...fields,
    };
}

test("typed energy accepts a comma or a point and only finite non-negative values", () => {
    expect(energyValue(" 0,75 ")).toBe(0.75);
    expect(energyValue("2.5")).toBe(2.5);
    expect(energyValue("0")).toBe(0);
    for (const text of ["", "  ", "-1", "abc", "Infinity"])
        expect(energyValue(text)).toBeNull();
});

test("days step across month and year ends", () => {
    expect(shiftDay("2026-12-31", 1)).toBe("2027-01-01");
    expect(shiftDay("2026-03-01", -1)).toBe("2026-02-28");
});

test("an interval's key is its start and end", () => {
    expect(intervalKey(row(8))).toBe(
        "2026-11-09T08:00:00Z/2026-11-09T09:00:00Z",
    );
});

test("the most frequent unavailable reason names one of its rows", () => {
    const rows = [
        row(1, { proposal_unavailable_reason: "settled" }),
        row(2, { proposal_unavailable_reason: "pending_request" }),
        row(3, { proposal_unavailable_reason: "pending_request" }),
        row(4),
    ];
    expect(mostFrequentReason(rows)).toBe(rows[1]);
    expect(mostFrequentReason([row(1)])).toBeUndefined();
});

test("intervals match by instant, not by their offset spelling", () => {
    const eight = row(8);
    expect(
        sameInterval(eight, {
            starts_at: "2026-11-09T11:00:00+03:00",
            ends_at: "2026-11-09T12:00:00+03:00",
        }),
    ).toBe(true);
    expect(
        sameInterval(eight, {
            starts_at: "2026-11-09T08:00:00Z",
            ends_at: "2026-11-09T08:30:00Z",
        }),
    ).toBe(false);
});

test("revertOutcome classifies exact, bounded, multiple and empty post-undo outcomes", () => {
    const hour = {
        starts_at: "2026-11-09T08:00:00Z",
        ends_at: "2026-11-09T09:00:00Z",
    };
    const halfHour = {
        starts_at: "2026-11-09T10:00:00Z",
        ends_at: "2026-11-09T10:30:00Z",
    };
    const offsetHour = {
        starts_at: "2026-11-09T09:30:00Z",
        ends_at: "2026-11-09T10:30:00Z",
    };
    expect(
        revertOutcome(
            {
                intervals: [
                    {
                        starts_at: "2026-11-09T11:00:00+03:00",
                        ends_at: "2026-11-09T12:00:00+03:00",
                        energy_mwh: 2,
                        quality: "valid",
                        source_kind: "earlier_entered",
                        provisional: false,
                    },
                ],
                token: "v1:earlier",
            },
            hour,
        ),
    ).toEqual({ kind: "earlier_entered", energy: 2 });
    expect(
        revertOutcome(
            {
                intervals: [
                    {
                        ...hour,
                        energy_mwh: 3,
                        quality: "valid",
                        source_kind: "meter",
                        provisional: false,
                    },
                ],
                token: "v1:meter",
            },
            hour,
        ),
    ).toEqual({ kind: "meter", energy: 3 });
    const widerMeter = {
        starts_at: "2026-11-09T10:00:00Z",
        ends_at: "2026-11-09T11:00:00Z",
        energy_mwh: 3.5,
        quality: "valid" as const,
        source_kind: "meter" as const,
        provisional: true,
    };
    expect(
        revertOutcome({ intervals: [widerMeter], token: "v1:wider" }, halfHour),
    ).toEqual({ kind: "bounded", entry: widerMeter });
    const partialEarlier = {
        starts_at: "2026-11-09T08:00:00Z",
        ends_at: "2026-11-09T08:30:00Z",
        energy_mwh: 1.25,
        quality: "valid" as const,
        source_kind: "earlier_entered" as const,
        provisional: false,
    };
    expect(
        revertOutcome(
            { intervals: [partialEarlier], token: "v1:partial" },
            hour,
        ),
    ).toEqual({ kind: "bounded", entry: partialEarlier });
    const twoMeters = [
        {
            starts_at: "2026-11-09T09:00:00Z",
            ends_at: "2026-11-09T10:00:00Z",
            energy_mwh: 3,
            quality: "valid" as const,
            source_kind: "meter" as const,
            provisional: false,
        },
        {
            starts_at: "2026-11-09T10:00:00Z",
            ends_at: "2026-11-09T11:00:00Z",
            energy_mwh: 4,
            quality: "valid" as const,
            source_kind: "meter" as const,
            provisional: false,
        },
    ];
    expect(
        revertOutcome({ intervals: twoMeters, token: "v1:two" }, offsetHour),
    ).toEqual({ kind: "multiple", entries: twoMeters });
    expect(revertOutcome({ intervals: [], token: "v1:empty" }, hour)).toEqual({
        kind: "none",
    });
    expect(revertOutcome(null, hour)).toBeNull();
    expect(
        revertOutcome(null, hour, {
            energy_mwh: 3,
            source_kind: "settlement_injection",
            aggregated: false,
        }),
    ).toEqual({ kind: "meter", energy: 3 });
    expect(
        revertOutcome(null, hour, {
            energy_mwh: 0,
            source_kind: "settlement_injection",
            aggregated: false,
        }),
    ).toEqual({ kind: "meter", energy: 0 });
    expect(
        revertOutcome(null, hour, {
            energy_mwh: 2,
            source_kind: "manual",
            aggregated: false,
        }),
    ).toEqual({ kind: "earlier_entered", energy: 2 });
    expect(
        revertOutcome(null, hour, {
            energy_mwh: 2.5,
            source_kind: "manual",
            aggregated: true,
        }),
    ).toBeNull();
});

test("only an implausible-value refusal offers to save anyway", () => {
    expect(
        saveFailure(
            new ApiError("Above capacity.", {
                status: 400,
                code: "production_implausible",
            }),
        ),
    ).toEqual({
        error: "Above capacity.",
        implausible: true,
        partialHourCoverage: false,
    });
    expect(
        saveFailure(
            new ApiError("Changed.", {
                status: 409,
                code: "production_revision_changed",
            }),
        ),
    ).toEqual({
        error: "Changed.",
        implausible: false,
        partialHourCoverage: false,
    });
    expect(saveFailure(new Error("Offline."))).toEqual({
        error: "Offline.",
        implausible: false,
        partialHourCoverage: false,
    });
});

test("the default view keeps intervals that overlap daylight and the whole producing range", () => {
    const value = (energy_mwh: number) => ({
        effective: {
            energy_mwh,
            quality: "valid",
            source: "operator",
            source_kind: "manual",
            provisional: false,
            aggregated: false,
        },
        provider_originals: [provider("x", "y", 1)],
    });
    const rows = [
        row(1, value(0)),
        row(2, value(0.1)),
        row(3),
        row(4, value(0.2)),
        row(5),
        row(6),
        row(17),
        row(18),
    ];
    const groups = groupIntervals(rows);
    expect(
        daylightGroups(groups, [
            {
                starts_at: "2026-11-09T05:30:00Z",
                ends_at: "2026-11-09T17:30:00Z",
            },
        ]),
    ).toEqual(groups.slice(1, 7));
    expect(daylightGroups(groups, [])).toEqual(groups.slice(1, 4));
    expect(daylightGroups(groupIntervals([row(1, value(0))]), [])).toEqual([]);
});

test("groups quarter-hour rows under read-only hours with watt-hour sums and whole-hour daylight filtering", () => {
    const eff = (
        energy_mwh: number,
        quality = "valid",
        provisional = false,
    ) => ({
        energy_mwh,
        quality,
        source: "operator",
        source_kind: provisional ? "realtime_generation" : "manual",
        provisional,
        aggregated: false,
    });
    const qRow = (
        starts_at: string,
        ends_at: string,
        fields: Partial<Interval> = {},
    ): Interval => ({
        ...row(0, fields),
        starts_at,
        ends_at,
    });

    // Hourly rows stay flat intervals without grouping.
    const hourly = [
        row(8, { effective: eff(1.2) }),
        row(9, { effective: eff(2.3) }),
    ];
    expect(groupIntervals(hourly).every((g) => g.kind === "interval")).toBe(
        true,
    );
    expect(isQuarterInterval(hourly[0]!)).toBe(false);

    // Quarter-hour day: hour 08 complete (0.1+0.2+0.3+0.4 === 1.0 exact via integer Wh),
    // hour 09 missing one quarter, hour 10 has one invalid quarter, hour 11 has outage+curtailed+provisional+pending.
    const quarters: Interval[] = [
        qRow("2026-11-09T07:00:00Z", "2026-11-09T07:15:00Z", {
            effective: eff(0),
        }),
        qRow("2026-11-09T07:15:00Z", "2026-11-09T07:30:00Z", {
            effective: eff(0),
        }),
        qRow("2026-11-09T07:30:00Z", "2026-11-09T07:45:00Z", {
            effective: eff(0),
        }),
        qRow("2026-11-09T07:45:00Z", "2026-11-09T08:00:00Z", {
            effective: eff(0),
        }),
        qRow("2026-11-09T08:00:00Z", "2026-11-09T08:15:00Z", {
            effective: eff(0.1),
        }),
        qRow("2026-11-09T08:15:00Z", "2026-11-09T08:30:00Z", {
            effective: eff(0.2),
        }),
        qRow("2026-11-09T08:30:00Z", "2026-11-09T08:45:00Z", {
            effective: eff(0.3),
        }),
        qRow("2026-11-09T08:45:00Z", "2026-11-09T09:00:00Z", {
            effective: eff(0.4),
        }),
        qRow("2026-11-09T09:00:00Z", "2026-11-09T09:15:00Z", {
            effective: eff(0.5),
        }),
        qRow("2026-11-09T09:15:00Z", "2026-11-09T09:30:00Z", {
            effective: null,
        }),
        qRow("2026-11-09T09:30:00Z", "2026-11-09T09:45:00Z", {
            effective: eff(0.5),
        }),
        qRow("2026-11-09T09:45:00Z", "2026-11-09T10:00:00Z", {
            effective: eff(0.5),
        }),
        qRow("2026-11-09T10:00:00Z", "2026-11-09T10:15:00Z", {
            effective: eff(0.25),
        }),
        qRow("2026-11-09T10:15:00Z", "2026-11-09T10:30:00Z", {
            effective: eff(0.25, "invalid"),
        }),
        qRow("2026-11-09T10:30:00Z", "2026-11-09T10:45:00Z", {
            effective: eff(0.25),
        }),
        qRow("2026-11-09T10:45:00Z", "2026-11-09T11:00:00Z", {
            effective: eff(0.25),
        }),
        qRow("2026-11-09T11:00:00Z", "2026-11-09T11:15:00Z", {
            effective: eff(0.1, "outage"),
            pending_request_id: 42,
        }),
        qRow("2026-11-09T11:15:00Z", "2026-11-09T11:30:00Z", {
            effective: eff(0.2, "curtailed"),
        }),
        qRow("2026-11-09T11:30:00Z", "2026-11-09T11:45:00Z", {
            effective: eff(0.3, "valid", true),
        }),
        qRow("2026-11-09T11:45:00Z", "2026-11-09T12:00:00Z", {
            effective: eff(0.4),
        }),
    ];
    expect(isQuarterInterval(quarters[0]!)).toBe(true);
    const groups = groupIntervals(quarters);
    expect(groups).toHaveLength(5);
    expect(groups[1]).toMatchObject({
        kind: "hour",
        starts_at: "2026-11-09T08:00:00.000Z",
        ends_at: "2026-11-09T09:00:00.000Z",
        totalMwh: 1,
        complete: true,
        missingCount: 0,
        hasInvalid: false,
    });
    expect(groups[2]).toMatchObject({
        kind: "hour",
        totalMwh: null,
        complete: false,
        missingCount: 1,
        hasInvalid: false,
    });
    expect(groups[3]).toMatchObject({
        kind: "hour",
        totalMwh: null,
        complete: false,
        hasInvalid: true,
    });
    expect(groups[4]).toMatchObject({
        kind: "hour",
        totalMwh: 1,
        complete: true,
        hasOutage: true,
        hasCurtailed: true,
        hasProvisional: true,
        hasPending: true,
    });

    // Sunrise at 07:45 retains the whole 07:00-08:00 hour group (all 4 quarters, never clipped).
    const lit = daylightGroups(groups, [
        { starts_at: "2026-11-09T07:45:00Z", ends_at: "2026-11-09T09:15:00Z" },
    ]);
    expect(lit).toHaveLength(5);
    expect(lit[0]?.kind === "hour" ? lit[0].rows : []).toHaveLength(4);

    // DST fall-back repeated 02:00-03:00 local hours in Europe/Berlin have distinct UTC group keys.
    const dstQuarters = [
        qRow("2026-10-25T00:00:00Z", "2026-10-25T00:15:00Z", {
            effective: eff(0.1),
        }),
        qRow("2026-10-25T00:15:00Z", "2026-10-25T00:30:00Z", {
            effective: eff(0.1),
        }),
        qRow("2026-10-25T00:30:00Z", "2026-10-25T00:45:00Z", {
            effective: eff(0.1),
        }),
        qRow("2026-10-25T00:45:00Z", "2026-10-25T01:00:00Z", {
            effective: eff(0.1),
        }),
        qRow("2026-10-25T01:00:00Z", "2026-10-25T01:15:00Z", {
            effective: eff(0.2),
        }),
        qRow("2026-10-25T01:15:00Z", "2026-10-25T01:30:00Z", {
            effective: eff(0.2),
        }),
        qRow("2026-10-25T01:30:00Z", "2026-10-25T01:45:00Z", {
            effective: eff(0.2),
        }),
        qRow("2026-10-25T01:45:00Z", "2026-10-25T02:00:00Z", {
            effective: eff(0.2),
        }),
    ];
    const dstGroups = groupIntervals(dstQuarters);
    expect(dstGroups).toHaveLength(2);
    expect(dstGroups[0]!.key).not.toBe(dstGroups[1]!.key);

    expect(
        saveFailure(
            new ApiError("Change all four quarters of this hour together.", {
                status: 400,
                code: "production_partial_hour_coverage",
            }),
        ),
    ).toEqual({
        error: "Change all four quarters of this hour together.",
        implausible: false,
        partialHourCoverage: true,
    });
});

test("revertibleHourGroup groups every removable entered row in the hour regardless of length or gaps", () => {
    const slot = (
        starts_at: string,
        ends_at: string,
        fields: Partial<Interval> = {},
    ): Interval => ({
        ...row(0, fields),
        starts_at,
        ends_at,
    });

    // Three entered quarters + 1 gap in 08:00-09:00 -> groups all 3 removable rows.
    const threeWithGap = [
        slot("2026-11-09T08:00:00Z", "2026-11-09T08:15:00Z", {
            can_revert: true,
            can_propose_revert: true,
        }),
        slot("2026-11-09T08:15:00Z", "2026-11-09T08:30:00Z", {
            can_revert: true,
            can_propose_revert: true,
        }),
        slot("2026-11-09T08:30:00Z", "2026-11-09T08:45:00Z", {
            can_revert: true,
            can_propose_revert: true,
        }),
        slot("2026-11-09T08:45:00Z", "2026-11-09T09:00:00Z", {
            can_revert: false,
            can_propose_revert: false,
        }),
    ];
    const adminThree = revertibleHourGroup(threeWithGap, threeWithGap[0]!);
    expect(adminThree?.rows).toHaveLength(3);
    expect(adminThree?.hour).toEqual({
        starts_at: "2026-11-09T08:00:00.000Z",
        ends_at: "2026-11-09T09:00:00.000Z",
    });

    // Viewer predicate follows the same grouping (respecting pending_request_id).
    const viewerRows = [
        slot("2026-11-09T08:00:00Z", "2026-11-09T08:15:00Z", {
            can_revert: false,
            can_propose_revert: true,
        }),
        slot("2026-11-09T08:15:00Z", "2026-11-09T08:30:00Z", {
            can_revert: false,
            can_propose_revert: true,
        }),
        slot("2026-11-09T08:30:00Z", "2026-11-09T08:45:00Z", {
            can_revert: false,
            can_propose_revert: true,
        }),
        slot("2026-11-09T08:45:00Z", "2026-11-09T09:00:00Z", {
            can_revert: false,
            can_propose_revert: false,
        }),
    ];
    const viewerGroup = revertibleHourGroup(
        viewerRows,
        viewerRows[0]!,
        (r) => r.can_propose_revert && r.pending_request_id == null,
    );
    expect(viewerGroup?.rows).toHaveLength(3);

    // Mixed half-hour + two quarters -> groups all 3 rows.
    const mixedThree = [
        slot("2026-11-09T08:00:00Z", "2026-11-09T08:30:00Z", {
            can_revert: true,
        }),
        slot("2026-11-09T08:30:00Z", "2026-11-09T08:45:00Z", {
            can_revert: true,
        }),
        slot("2026-11-09T08:45:00Z", "2026-11-09T09:00:00Z", {
            can_revert: true,
        }),
    ];
    expect(revertibleHourGroup(mixedThree, mixedThree[0]!)?.rows).toHaveLength(
        3,
    );

    // Two halves -> 2 rows; 4 quarters -> 4 rows; single row -> null.
    const twoHalves = [
        slot("2026-11-09T08:00:00Z", "2026-11-09T08:30:00Z", {
            can_revert: true,
        }),
        slot("2026-11-09T08:30:00Z", "2026-11-09T09:00:00Z", {
            can_revert: true,
        }),
    ];
    expect(revertibleHourGroup(twoHalves, twoHalves[0]!)?.rows).toHaveLength(2);
    expect(revertibleHourGroup([twoHalves[0]!], twoHalves[0]!)).toBeNull();
});

test("groupIntervals anchors hour buckets on local day start when the first stored quarter is missing", () => {
    const qRow = (
        starts_at: string,
        ends_at: string,
        energy: number,
    ): Interval => ({
        ...row(0),
        starts_at,
        ends_at,
        effective: {
            energy_mwh: energy,
            quality: "valid",
            source: "operator",
            source_kind: "manual",
            provisional: false,
            aggregated: false,
        },
    });
    const rows = [
        qRow("2026-11-09T00:15:00Z", "2026-11-09T00:30:00Z", 0.25),
        qRow("2026-11-09T00:30:00Z", "2026-11-09T00:45:00Z", 0.25),
        qRow("2026-11-09T00:45:00Z", "2026-11-09T01:00:00Z", 0.25),
        qRow("2026-11-09T01:00:00Z", "2026-11-09T01:15:00Z", 0.5),
    ];
    const groups = groupIntervals(rows);
    expect(groups).toHaveLength(2);
    expect(groups[0]).toMatchObject({
        kind: "hour",
        starts_at: "2026-11-09T00:00:00.000Z",
        ends_at: "2026-11-09T01:00:00.000Z",
        complete: false,
        totalMwh: null,
    });
    expect(groups[0]?.kind === "hour" ? groups[0].rows : []).toHaveLength(3);
    expect(groups[1]).toMatchObject({
        kind: "hour",
        starts_at: "2026-11-09T01:00:00.000Z",
        ends_at: "2026-11-09T02:00:00.000Z",
        complete: false,
        totalMwh: null,
    });
});

test("hourTotalMwh sums complete tiled readings on the 1 Wh grid and returns null on gaps or invalid quality", () => {
    const startMs = Date.parse("2026-11-09T05:00:00Z");
    const endMs = Date.parse("2026-11-09T06:00:00Z");
    const full = [
        {
            starts_at: "2026-11-09T05:00:00Z",
            ends_at: "2026-11-09T05:15:00Z",
            energy_mwh: 0.044,
            quality: "valid",
        },
        {
            starts_at: "2026-11-09T05:15:00Z",
            ends_at: "2026-11-09T05:30:00Z",
            energy_mwh: 0.045,
            quality: "valid",
        },
        {
            starts_at: "2026-11-09T05:30:00Z",
            ends_at: "2026-11-09T05:45:00Z",
            energy_mwh: 0.046,
            quality: "curtailed",
        },
        {
            starts_at: "2026-11-09T05:45:00Z",
            ends_at: "2026-11-09T06:00:00Z",
            energy_mwh: 0.047,
            quality: "valid",
        },
    ];
    expect(hourTotalMwh(startMs, endMs, full)).toBe(0.182);
    expect(hourTotalMwh(startMs, endMs, full.slice(0, 3))).toBeNull();
    expect(
        hourTotalMwh(startMs, endMs, [
            ...full.slice(0, 3),
            { ...full[3]!, quality: "invalid" },
        ]),
    ).toBeNull();
    expect(
        hourTotalMwh(startMs, endMs, [
            ...full.slice(0, 3),
            { ...full[3]!, energy_mwh: null },
        ]),
    ).toBeNull();
});

test("a mark every value of the day carries is said once, and uploaded values are named only beside official readings", () => {
    const value = (hour: number, source: string, fields = {}) =>
        row(hour, {
            effective: {
                energy_mwh: 1,
                quality: "valid",
                source,
                source_kind: "manual",
                provisional: false,
                aggregated: false,
            },
            observation: {
                id: hour,
                configuration_id: 1,
                measurement_basis: "net_export",
                starts_at: row(hour).starts_at,
                ends_at: row(hour).ends_at,
                energy_mwh: 1,
                quality: "valid",
                source,
                created_at: "2026-11-10T06:00:00Z",
                supersedes_id: null,
                is_reverted: false,
            },
            ...fields,
        });
    const official = (hour: number, source_kind: string) =>
        row(hour, {
            effective: {
                energy_mwh: 1,
                quality: "valid",
                source: "epias",
                source_kind,
                provisional: source_kind === "realtime_generation",
                aggregated: false,
            },
        });
    const typed = value(8, "operator");
    const uploaded = value(9, "meter");
    const beforeMarketCode = (hour: number, source: string) =>
        row(hour, {
            effective: value(hour, source).effective,
        });
    const provisional = official(10, "realtime_generation");
    const settled = official(11, "settlement_injection");
    const corrected = value(12, "operator", {
        provider_originals: [provider(row(12).starts_at, row(12).ends_at, 2)],
    });

    expect(
        [typed, uploaded, provisional, settled, corrected, row(13)].map(
            (interval) => sourceMark(interval, true),
        ),
    ).toEqual(["manual", "uploaded", "provisional", null, "corrected", null]);
    expect(sourceMark(uploaded, false)).toBeNull();
    expect(
        ["operator", "meter", "Substation log"].map((source) =>
            sourceMark(beforeMarketCode(9, source), true),
        ),
    ).toEqual(["manual", "uploaded", "uploaded"]);

    expect(sharedMark([provisional, row(13)], true)).toBe("provisional");
    expect(sharedMark([typed], false)).toBe("manual");
    expect(sharedMark([provisional, typed], true)).toBeNull();
    expect(sharedMark([corrected], true)).toBeNull();
    expect(sharedMark([settled], true)).toBeNull();
    expect(sharedMark([row(13)], true)).toBeNull();
});

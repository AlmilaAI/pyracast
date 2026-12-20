import type { components } from "@/lib/schema";
import { ApiError } from "@/lib/api/errors";
import type { ThousandsDotIssue } from "@/lib/format/number";
import type { Quality } from "@/lib/production";

export type History = components["schemas"]["ProductionHistoryOutput"];
export type Interval = components["schemas"]["ProductionIntervalOutput"];
export type EnergyUnit = components["schemas"]["UnitEnum"];

// `payload` names the write apart from the revision it is sent against; `change` is the row it sends.
export type Write = {
    payload: string;
    action: "set" | "revert";
    unit: EnergyUnit;
    displayUnit: EnergyUnit;
    decimals: number;
    change: components["schemas"]["ProductionChangeRow"];
    confirmImplausible: boolean;
};

export type Draft = {
    key: string;
    unit: EnergyUnit;
    decimals: number;
    energy: string;
    energyDirty: boolean;
    preservedEnergyMwh?: number;
    quality: Quality;
    // The values the editor opened with, never a refreshed row.
    opened: { energy: string; quality: Quality };
    confirmedDecimal?: string;
    expectedRevision: number | null;
    revertEffective: Interval["revert_effective"];
    attempt?: Write;
};

// A failed read of the editor's current values is told until a later read answers.
type WriteIssue = {
    error: unknown;
    implausible: boolean;
    partialHourCoverage?: boolean;
    action?: "set" | "revert";
    read?: true;
};
export type EditorIssue =
    "invalid_energy" | "too_many_decimals" | ThousandsDotIssue | WriteIssue;

export function isThousandsDotIssue(
    issue: EditorIssue,
): issue is ThousandsDotIssue {
    return (
        typeof issue === "object" &&
        "kind" in issue &&
        (issue.kind === "single_dot" ||
            issue.kind === "multi_dot" ||
            issue.kind === "single_comma" ||
            issue.kind === "multi_comma")
    );
}

// Why an editor can no longer act: its interval went away, holds the member's own request, or its day is not shown.
type OrphanCause = "unavailable" | "held" | "day_left";

export type GroupRevertOutcome = NonNullable<Interval["revert_effective"]>;

export type Editor =
    | { status: "closed" }
    // An editor its reload returned to editing says so until it is changed.
    | ({ status: "editing"; reloaded?: true } & Draft)
    | ({ status: "saving"; write: Write } & Draft)
    | ({ status: "reloading" } & Draft)
    | ({ status: "failed"; issue: EditorIssue } & Draft)
    | ({ status: "group_revert_previewing"; groupRows: Interval[] } & Draft)
    | ({
          status: "group_revert_ready";
          groupRows: Interval[];
          groupOutcome: GroupRevertOutcome;
          groupTokens: Readonly<Record<string, string>>;
      } & Draft)
    | ({
          status: "group_revert_saving";
          groupRows: Interval[];
          groupOutcome: GroupRevertOutcome;
          groupTokens: Readonly<Record<string, string>>;
      } & Draft)
    // A write still running when its interval became unavailable keeps the controls locked until it ends.
    | ({
          status: "orphaned";
          cause: OrphanCause;
          pendingWrite: boolean;
          write?: Write;
          error?: unknown;
      } & Draft);

type Bounds = Pick<Interval, "starts_at" | "ends_at">;

const HOUR_MS = 3_600_000;
const QUARTER_MS = 15 * 60_000;

function overlaps(a: Bounds, b: Bounds) {
    return (
        Date.parse(a.starts_at) < Date.parse(b.ends_at) &&
        Date.parse(a.ends_at) > Date.parse(b.starts_at)
    );
}

export function isQuarterInterval(row: Bounds): boolean {
    return Date.parse(row.ends_at) - Date.parse(row.starts_at) === QUARTER_MS;
}

export type ProductionGroup =
    | {
          kind: "interval";
          key: string;
          starts_at: string;
          ends_at: string;
          row: Interval;
      }
    | {
          kind: "hour";
          key: string;
          starts_at: string;
          ends_at: string;
          rows: Interval[];
          totalMwh: number | null;
          complete: boolean;
          missingCount: number;
          hasInvalid: boolean;
          hasOutage: boolean;
          hasCurtailed: boolean;
          hasProvisional: boolean;
          hasPending: boolean;
      };

export function groupIntervals(intervals: Interval[]): ProductionGroup[] {
    if (intervals.length === 0) return [];
    const dayStartMs = Date.parse(intervals[0]!.starts_at);
    const buckets = new Map<number, Interval[]>();
    for (const row of intervals) {
        const index = Math.floor(
            (Date.parse(row.starts_at) - dayStartMs) / HOUR_MS,
        );
        const bucket = buckets.get(index);
        if (bucket) bucket.push(row);
        else buckets.set(index, [row]);
    }
    const groups: ProductionGroup[] = [];
    for (const [index, bucket] of buckets) {
        if (!bucket.some(isQuarterInterval)) {
            for (const row of bucket) {
                groups.push({
                    kind: "interval",
                    key: intervalKey(row),
                    starts_at: row.starts_at,
                    ends_at: row.ends_at,
                    row,
                });
            }
            continue;
        }
        const hourStartMs = dayStartMs + index * HOUR_MS;
        const hourEndMs = hourStartMs + HOUR_MS;
        const starts_at = new Date(hourStartMs).toISOString();
        const ends_at = new Date(hourEndMs).toISOString();
        const ordered = [...bucket].sort(
            (a, b) => Date.parse(a.starts_at) - Date.parse(b.starts_at),
        );
        let cursor = hourStartMs;
        let totalWh = 0;
        let validTile = true;
        for (const row of ordered) {
            const startMs = Date.parse(row.starts_at);
            const endMs = Date.parse(row.ends_at);
            if (
                startMs !== cursor ||
                endMs <= cursor ||
                endMs > hourEndMs ||
                row.effective == null ||
                row.effective.quality === "invalid"
            ) {
                validTile = false;
                break;
            }
            totalWh += Math.round(row.effective.energy_mwh * 1e6);
            cursor = endMs;
        }
        const complete = validTile && cursor === hourEndMs;
        groups.push({
            kind: "hour",
            key: `${starts_at}/${ends_at}`,
            starts_at,
            ends_at,
            rows: bucket,
            totalMwh: complete ? totalWh / 1e6 : null,
            complete,
            missingCount: bucket.filter((r) => r.effective == null).length,
            hasInvalid: bucket.some((r) => r.effective?.quality === "invalid"),
            hasOutage: bucket.some((r) => r.effective?.quality === "outage"),
            hasCurtailed: bucket.some(
                (r) => r.effective?.quality === "curtailed",
            ),
            hasProvisional: bucket.some(
                (r) => r.effective?.provisional === true,
            ),
            hasPending: bucket.some((r) => r.pending_request_id != null),
        });
    }
    return groups;
}

// The default view: groups that overlap daylight, and every group from the first to the last one with production.
export function daylightGroups(
    groups: ProductionGroup[],
    windows: readonly Bounds[],
): ProductionGroup[] {
    const producing = (group: ProductionGroup) =>
        group.kind === "interval"
            ? (group.row.effective?.energy_mwh ?? 0) > 0
            : group.rows.some((row) => (row.effective?.energy_mwh ?? 0) > 0);
    const first = groups.findIndex(producing);
    const last = groups.findLastIndex(producing);
    return groups.filter(
        (group, index) =>
            (first !== -1 && index >= first && index <= last) ||
            windows.some((window) => overlaps(group, window)),
    );
}

export function revertibleHourGroup(
    rows: readonly Interval[],
    target: Interval,
): { hour: Bounds; rows: Interval[] } | null {
    if (rows.length === 0) return null;
    const dayStartMs = Date.parse(rows[0]!.starts_at);
    const index = Math.floor(
        (Date.parse(target.starts_at) - dayStartMs) / HOUR_MS,
    );
    const hourStartMs = dayStartMs + index * HOUR_MS;
    const hourEndMs = hourStartMs + HOUR_MS;
    const candidates = rows
        .filter(
            (r) =>
                r.can_revert &&
                Math.floor((Date.parse(r.starts_at) - dayStartMs) / HOUR_MS) ===
                    index,
        )
        .sort((a, b) => Date.parse(a.starts_at) - Date.parse(b.starts_at));
    if (candidates.length < 2) return null;
    let cursor = hourStartMs;
    for (const r of candidates) {
        const s = Date.parse(r.starts_at);
        const e = Date.parse(r.ends_at);
        if (s !== cursor || e <= cursor || e > hourEndMs) return null;
        cursor = e;
    }
    if (cursor !== hourEndMs) return null;
    return {
        hour: {
            starts_at: new Date(hourStartMs).toISOString(),
            ends_at: new Date(hourEndMs).toISOString(),
        },
        rows: candidates,
    };
}

export function intervalKey(row: Pick<Interval, "starts_at" | "ends_at">) {
    return `${row.starts_at}/${row.ends_at}`;
}

// Energy as typed in the editor's bound unit, with a comma or a point as the decimal separator; null unless finite and non-negative.
export function energyValue(text: string) {
    const trimmed = text.trim();
    if (!trimmed || !/^(?:\d+(?:[.,]\d+)?|[.,]\d+)$/.test(trimmed)) return null;
    const value = Number(trimmed.replace(",", "."));
    return Number.isFinite(value) && value >= 0 ? value : null;
}

export function fitsDecimals(text: string, decimals: number): boolean {
    const trimmed = text.trim();
    const match = /^\d*[.,](\d+)$/.exec(trimmed);
    if (!match) return true;
    return match[1]!.replace(/0+$/, "").length <= decimals;
}

export function shiftDay(day: string, offset: number) {
    const date = new Date(`${day}T12:00:00Z`);
    date.setUTCDate(date.getUTCDate() + offset);
    return date.toISOString().slice(0, 10);
}

export function mostFrequentReason(rows: Interval[]) {
    const counts = new Map<string, number>();
    for (const row of rows) {
        const code = row.proposal_unavailable_reason;
        if (code) counts.set(code, (counts.get(code) ?? 0) + 1);
    }
    let best: Interval | undefined;
    let most = 0;
    for (const row of rows) {
        const count = counts.get(row.proposal_unavailable_reason ?? "") ?? 0;
        if (count > most) {
            best = row;
            most = count;
        }
    }
    return best;
}

export function sameInterval(a: Bounds, b: Bounds) {
    return (
        Date.parse(a.starts_at) === Date.parse(b.starts_at) &&
        Date.parse(a.ends_at) === Date.parse(b.ends_at)
    );
}

export function saveFailure(error: unknown) {
    return {
        error: (error as Error).message,
        implausible:
            error instanceof ApiError &&
            error.code === "production_implausible",
        partialHourCoverage:
            error instanceof ApiError &&
            error.code === "production_partial_hour_coverage",
    };
}

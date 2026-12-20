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
type WriteIssue = { error: unknown; implausible: boolean; read?: true };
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

export type Editor =
    | { status: "closed" }
    // An editor its reload returned to editing says so until it is changed.
    | ({ status: "editing"; reloaded?: true } & Draft)
    | ({ status: "saving"; write: Write } & Draft)
    | ({ status: "reloading" } & Draft)
    | ({ status: "failed"; issue: EditorIssue } & Draft)
    // A write still running when its interval became unavailable keeps the controls locked until it ends.
    | ({
          status: "orphaned";
          cause: OrphanCause;
          pendingWrite: boolean;
          write?: Write;
          error?: unknown;
      } & Draft);

type Bounds = Pick<Interval, "starts_at" | "ends_at">;

function overlaps(a: Bounds, b: Bounds) {
    return (
        Date.parse(a.starts_at) < Date.parse(b.ends_at) &&
        Date.parse(a.ends_at) > Date.parse(b.starts_at)
    );
}

// The default view: intervals that overlap daylight, and every interval from the first to the last one with production.
export function daylightRows(rows: Interval[], windows: readonly Bounds[]) {
    const producing = (row: Interval) => (row.effective?.energy_mwh ?? 0) > 0;
    const first = rows.findIndex(producing);
    const last = rows.findLastIndex(producing);
    return rows.filter(
        (row, index) =>
            (first !== -1 && index >= first && index <= last) ||
            windows.some((window) => overlaps(row, window)),
    );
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
    };
}

import type { components } from "@/lib/schema";
import { ApiError } from "@/lib/api/errors";
import type { Quality } from "@/lib/production";

export type History = components["schemas"]["ProductionHistoryOutput"];
export type Interval = components["schemas"]["ProductionIntervalOutput"];

// `payload` names the write apart from the revision it is sent against; `change` is the row it sends.
export type Write = {
    payload: string;
    action: "set" | "revert";
    change: components["schemas"]["ProductionChangeRow"];
    confirmImplausible: boolean;
};

export type Draft = {
    key: string;
    energy: string;
    quality: Quality;
    // The values the editor opened with, never a refreshed row.
    opened: { energy: string; quality: Quality };
    expectedRevision: number | null;
    attempt?: Write;
};

// A failed read of the editor's current values is told until a later read answers.
type WriteIssue = { error: unknown; implausible: boolean; read?: true };
type EditorIssue = "invalid_energy" | WriteIssue;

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

// Energy as typed in MWh, with a comma or a point as the decimal separator; null unless finite and non-negative.
export function energyValue(text: string) {
    const value = Number(text.trim().replace(",", "."));
    return text.trim() && Number.isFinite(value) && value >= 0 ? value : null;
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

export type RevertOutcome =
    { kind: "restore"; energy: number } | { kind: "remove" } | { kind: "none" };

export function revertOutcome(
    row: Pick<Interval, "starts_at" | "ends_at" | "provider_originals">,
    rows: readonly Pick<Interval, "observation">[],
): RevertOutcome {
    const [only, ...others] = row.provider_originals;
    if (!only) return { kind: "none" };
    return !others.length &&
        sameInterval(only, row) &&
        rows.filter(
            ({ observation }) => observation && overlaps(observation, only),
        ).length < 2
        ? { kind: "restore", energy: only.energy_mwh }
        : { kind: "remove" };
}

export function saveFailure(error: unknown) {
    return {
        error: (error as Error).message,
        implausible:
            error instanceof ApiError &&
            error.code === "production_implausible",
    };
}

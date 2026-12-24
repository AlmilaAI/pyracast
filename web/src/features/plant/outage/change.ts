import { ApiError } from "@/lib/api/errors";
import { serverTrim } from "@/lib/idempotency";
import type { OutageChange, OutageRow } from "./model";

export function contentOf(change: OutageChange) {
    return {
        action: change.action,
        ...(change.action === "create"
            ? {}
            : { incident_id: change.outage.id }),
        ...(change.action === "create" || change.action === "update"
            ? { values: change.values }
            : {}),
        ...(change.action === "create" && change.further?.length
            ? { further_periods: change.further }
            : {}),
        ...(change.action === "resolve"
            ? {
                  ends_at: change.ends_at,
                  ...(change.stations_back
                      ? { stations_back: change.stations_back }
                      : {}),
              }
            : {}),
        // The server strips the reason before it compares a proposal with an earlier one.
        ...(change.action === "cancel"
            ? { reason: serverTrim(change.reason) }
            : {}),
    };
}

export function hasPendingChange(row: OutageRow) {
    return (
        row.pending_request_id != null || row.pending_return_request_id != null
    );
}

function isOutage(value: unknown): value is OutageRow {
    return (
        !!value &&
        typeof value === "object" &&
        "id" in value &&
        typeof value.id === "number" &&
        "revision" in value &&
        typeof value.revision === "number"
    );
}

// The outage as it now stands, with the member's own pending request, from a conflict answer about this outage.
export function staleVersion(error: unknown, id: number): OutageRow | null {
    if (
        !(error instanceof ApiError) ||
        error.code !== "incident_revision_changed" ||
        !error.body ||
        typeof error.body !== "object" ||
        !("current" in error.body)
    )
        return null;
    const current = error.body.current;
    return isOutage(current) && current.id === id ? current : null;
}

export type Repeats = (change: OutageChange) => boolean;

export function repeatsWith(
    repeats: Repeats,
    changeOf: (data: FormData) => OutageChange,
) {
    return (data: FormData) => {
        try {
            return repeats(changeOf(data));
        } catch {
            return false;
        }
    };
}

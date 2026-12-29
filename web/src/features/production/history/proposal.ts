import { ApiError } from "@/lib/api/errors";
import { unscaleDecimal } from "@/lib/format/number";
import type { Quality } from "@/lib/production";
import type { components } from "@/lib/schema";
import {
    intervalKey,
    sameInterval,
    type EnergyUnit,
    type Interval,
} from "./model";

type ChangeRow = components["schemas"]["ProductionChangeRow"];
type PreviewRow = components["schemas"]["ProductionChangePreviewRow"];
export type RevertEffective = Interval["revert_effective"];

export type BatchPreview =
    | { status: "idle" }
    | { status: "loading"; signature: string; attempt: number }
    | {
          status: "ready";
          signature: string;
          outcomes: Readonly<Record<string, RevertEffective>>;
      }
    | { status: "failed"; signature: string; error: unknown };

export type StagedChange = {
    key: string;
    starts_at: string;
    ends_at: string;
    expectedRevision: number | null;
} & (
    | ({ action: "set"; quality: Quality; qualityUntouched?: true } & (
          | { energy: number; preservedEnergyMwh?: undefined }
          | { preservedEnergyMwh: number; energy?: undefined }
      ))
    | { action: "revert"; revertEffective: Interval["revert_effective"] }
);

export function proposalUnit(
    items: readonly StagedChange[],
    draftUnit: EnergyUnit,
): EnergyUnit {
    return items.some(
        (item) =>
            item.action === "set" && item.preservedEnergyMwh !== undefined,
    )
        ? "MWh"
        : draftUnit;
}

export type Refusal = { key: string; message: string };

// Refused fields that name no item: the reason, and those of the request as a whole.
export type FieldRefusals = { reason?: string; general: string[] };

export type ProposalSend =
    | { status: "idle" }
    | { status: "sending" }
    | {
          status: "failed";
          error: unknown;
          refusals: Refusal[];
          fields: FieldRefusals;
      };

const ITEM_FIELD = /^changes\.(\d+)(?:\.|$)/;

// The member's own pending request of an interval is revised by withdrawing it, never by a second one.
export function canStage(row: Interval, action: "set" | "revert" = "set") {
    return (
        row.pending_request_id == null &&
        (action === "revert" ? row.can_propose_revert : row.can_propose)
    );
}

export function stageChange(
    items: readonly StagedChange[],
    change: StagedChange,
): StagedChange[] {
    return [...items.filter((item) => item.key !== change.key), change].sort(
        (a, b) => Date.parse(a.starts_at) - Date.parse(b.starts_at),
    );
}

export function unstageChanges(
    items: readonly StagedChange[],
    keys: ReadonlySet<string>,
) {
    return items.filter((item) => !keys.has(item.key));
}

export function unstageChange(items: readonly StagedChange[], key: string) {
    return unstageChanges(items, new Set([key]));
}

// A staged change that can no longer be sent: its interval left the day, cannot be staged any more, has a newer revision, or its post-undo outcome changed.
export function changedSinceStaged(
    items: readonly StagedChange[],
    rows: readonly Interval[],
): Set<string> {
    const current = new Map(rows.map((row) => [intervalKey(row), row]));
    return new Set(
        items
            .filter((item) => {
                const row = current.get(item.key);
                return (
                    !row ||
                    !canStage(row, item.action) ||
                    row.revision_id !== item.expectedRevision ||
                    (item.action === "revert" &&
                        (row.revert_effective?.token ?? null) !==
                            (item.revertEffective?.token ?? null))
                );
            })
            .map((item) => item.key),
    );
}

// Multiple staged changes that include a removal can interact over shared meter hours or
// earlier entries, so their combined post-undo outcomes come from the server batch preview.
export function needsBatchPreview(items: readonly StagedChange[]) {
    return items.length > 1 && items.some((item) => item.action === "revert");
}

export function batchPreviewSignature(
    items: readonly StagedChange[],
    draftUnit: EnergyUnit = "MWh",
) {
    const wireUnit = proposalUnit(items, draftUnit);
    return JSON.stringify([
        draftUnit,
        wireUnit,
        items.map((item) =>
            item.action === "set"
                ? [
                      item.key,
                      item.expectedRevision,
                      item.action,
                      item.preservedEnergyMwh !== undefined,
                      item.preservedEnergyMwh ?? item.energy,
                      item.quality,
                  ]
                : [item.key, item.expectedRevision, item.action],
        ),
    ]);
}

export function initialBatchPreview(
    items: readonly StagedChange[],
    attempt = 1,
    unit: EnergyUnit = "MWh",
): BatchPreview {
    return needsBatchPreview(items)
        ? {
              status: "loading",
              signature: batchPreviewSignature(items, unit),
              attempt,
          }
        : { status: "idle" };
}

export function effectiveRevertFor(
    item: Extract<StagedChange, { action: "revert" }>,
    items: readonly StagedChange[],
    preview: BatchPreview,
    unit: EnergyUnit = "MWh",
): RevertEffective {
    if (!needsBatchPreview(items)) return item.revertEffective;
    return preview.status === "ready" &&
        preview.signature === batchPreviewSignature(items, unit)
        ? (preview.outcomes[item.key] ?? null)
        : null;
}

export function batchPreviewOutcomes(
    items: readonly StagedChange[],
    response: readonly {
        starts_at: string;
        ends_at: string;
        revert_effective: RevertEffective;
    }[],
): Record<string, RevertEffective> {
    const outcomes: Record<string, RevertEffective> = {};
    for (const item of items) {
        if (item.action !== "revert") continue;
        const matched = response.find((entry) => sameInterval(entry, item));
        outcomes[item.key] = matched?.revert_effective ?? null;
    }
    return outcomes;
}

function changeRow(
    item: StagedChange,
    wireUnit: EnergyUnit,
    draftUnit: EnergyUnit,
): PreviewRow {
    return {
        starts_at: item.starts_at,
        ends_at: item.ends_at,
        expected_revision_id: item.expectedRevision,
        action: item.action,
        source: "operator",
        ...(item.action === "set"
            ? {
                  energy:
                      item.preservedEnergyMwh !== undefined
                          ? item.preservedEnergyMwh
                          : wireUnit === "MWh" && draftUnit === "kWh"
                            ? unscaleDecimal(item.energy, 1000)
                            : item.energy,
                  quality: item.quality,
              }
            : { quality: "valid" }),
    };
}

export function previewChanges(
    items: readonly StagedChange[],
    draftUnit: EnergyUnit = "MWh",
): PreviewRow[] {
    const wireUnit = proposalUnit(items, draftUnit);
    return items.map((item) => changeRow(item, wireUnit, draftUnit));
}

const IDLE_PREVIEW: BatchPreview = Object.freeze({ status: "idle" });

// An edit on this screen is the operator's value; a revert ignores quality and source.
export function proposalChanges(
    items: readonly StagedChange[],
    preview: BatchPreview = IDLE_PREVIEW,
    draftUnit: EnergyUnit = "MWh",
): ChangeRow[] {
    const wireUnit = proposalUnit(items, draftUnit);
    return items.map((item) => {
        const token =
            item.action === "revert"
                ? effectiveRevertFor(item, items, preview, draftUnit)?.token
                : undefined;
        return {
            ...changeRow(item, wireUnit, draftUnit),
            ...(token !== undefined && { expected_revert_token: token }),
        };
    });
}

// The API names a refused item by its position in the sent list, as "changes.<index>.<field>".
export function refusals(
    error: unknown,
    items: readonly StagedChange[],
): Refusal[] {
    if (!(error instanceof ApiError)) return [];
    const messages = new Map<number, string[]>();
    for (const [field, message] of Object.entries(error.fields)) {
        const match = ITEM_FIELD.exec(field);
        if (match)
            messages.set(Number(match[1]), [
                ...(messages.get(Number(match[1])) ?? []),
                message,
            ]);
    }
    return items.flatMap((item, index) => {
        const found = messages.get(index);
        return found ? [{ key: item.key, message: found.join(" ") }] : [];
    });
}

export function fieldRefusals(error: unknown): FieldRefusals {
    const refused: FieldRefusals = { general: [] };
    if (!(error instanceof ApiError)) return refused;
    for (const [field, message] of Object.entries(error.fields)) {
        if (!message || ITEM_FIELD.test(field)) continue;
        if (field === "reason") refused.reason = message;
        else refused.general.push(message);
    }
    return refused;
}

import { UnconfirmedError } from "@/lib/api/errors";
import {
    ambiguousThousandsDot,
    formatEditableStored,
    storageEnergyDecimals,
} from "@/lib/format/number";
import { outstandingAfter, serverTrim } from "@/lib/idempotency";
import type { Quality } from "@/lib/production";
import { qualityOf } from "@/lib/production";
import {
    energyValue,
    fitsDecimals,
    intervalKey,
    isThousandsDotIssue,
    type Draft,
    type Editor,
    type EnergyUnit,
    type GroupRevertOutcome,
    type History,
    type Interval,
    type Write,
} from "./model";
import {
    batchPreviewSignature,
    canStage,
    changedSinceStaged,
    initialBatchPreview,
    needsBatchPreview,
    stageChange,
    unstageChange,
    unstageChanges,
    type BatchPreview,
    type FieldRefusals,
    type ProposalSend,
    type Refusal,
    type RevertEffective,
    type StagedChange,
} from "./proposal";

// What the viewer does with a row: an administrator writes it, any other member proposes, nobody acts without a configuration.
export type Access = "direct" | "propose" | "none";

export type Proposal = {
    day: string;
    unit: EnergyUnit;
    decimals: number;
    items: StagedChange[];
    reason: string;
    send: ProposalSend;
    batchPreview: BatchPreview;
};

// The one state of the production history screen; every control is derived from it and the shown day's rows.
export type Screen = {
    day: string;
    access: Access;
    fullDay: boolean;
    editor: Editor;
    draft: Proposal | null;
};

export type ScreenEvent =
    | {
          type: "open";
          row: Interval;
          reveal?: boolean;
          unit: EnergyUnit;
          decimals: number;
          locale?: string;
      }
    | { type: "change"; energy?: string; quality?: Quality }
    | { type: "confirmDecimal"; value: string }
    | {
          type: "unitChanged";
          unit: EnergyUnit;
          decimals: number;
          locale?: string;
      }
    | { type: "cancel" }
    | {
          type: "stage";
          row: Interval;
          action: "set" | "revert";
          locale?: string;
      }
    | { type: "stageGroupRevert"; rows: readonly Interval[] }
    | { type: "remove"; key: string }
    | { type: "removeMany"; keys: readonly string[] }
    | { type: "discard" }
    | { type: "reason"; text: string }
    | { type: "send"; rows: readonly Interval[] | undefined }
    | { type: "sent" }
    | {
          type: "sendFailed";
          error: unknown;
          refusals: Refusal[];
          fields: FieldRefusals;
      }
    | {
          type: "save";
          row: Interval;
          action: "set" | "revert";
          confirmImplausible?: boolean;
          locale?: string;
      }
    | { type: "repeat" }
    | { type: "saved" }
    | {
          type: "saveFailed";
          error: unknown;
          implausible: boolean;
          partialHourCoverage?: boolean;
      }
    | { type: "groupRevertPreview"; groupRows: Interval[] }
    | {
          type: "groupRevertPreviewLoaded";
          groupOutcome: GroupRevertOutcome;
          groupTokens: Readonly<Record<string, string>>;
      }
    | { type: "groupRevertPreviewFailed"; error: unknown }
    | { type: "groupRevertConfirm" }
    | { type: "groupRevertSaved" }
    | { type: "groupRevertFailed"; error: unknown }
    | { type: "reload" }
    | { type: "reloadFailed"; key: string; error: unknown }
    | {
          type: "previewLoaded";
          signature: string;
          outcomes: Readonly<Record<string, RevertEffective>>;
      }
    | { type: "previewFailed"; signature: string; error: unknown }
    | { type: "reloadPreview" }
    | { type: "dayShown"; day: string }
    | { type: "rowsLoaded"; day: string; history: History }
    | { type: "accessChanged"; access: Access }
    | { type: "fullDay"; on: boolean };

export type Controls = {
    dayNav: boolean;
    fullDay: boolean;
    refresh: boolean;
    rowActions: boolean;
    away: boolean;
    held: ReadonlySet<string>;
    stale: ReadonlySet<string>;
    editable: ReadonlySet<string>;
    remove: boolean;
    discard: boolean;
    reason: boolean;
    send: boolean;
};

const CLOSED: Editor = { status: "closed" };
const IDLE: ProposalSend = { status: "idle" };
const PREVIEW_IDLE: BatchPreview = { status: "idle" };

function nextAttempt(preview: BatchPreview) {
    return preview.status === "loading" ? preview.attempt + 1 : 1;
}

export function initialScreen(day: string, access: Access): Screen {
    return { day, access, fullDay: false, editor: CLOSED, draft: null };
}

export function canAct(access: Access, row: Interval) {
    if (access === "direct") {
        return (
            row.can_edit ||
            (row.can_revert &&
                row.edit_unavailable_reason === "unsupported_interval")
        );
    }
    return (
        access === "propose" &&
        (canStage(row, "set") ||
            (canStage(row, "revert") &&
                row.proposal_unavailable_reason === "unsupported_interval"))
    );
}

// A write still running keeps its editor until the write ends.
function runningWrite(editor: Editor): Write | null {
    if (editor.status === "saving") return editor.write;
    return editor.status === "orphaned" && editor.pendingWrite
        ? (editor.write ?? null)
        : null;
}

function writing(editor: Editor) {
    return (
        runningWrite(editor) !== null || editor.status === "group_revert_saving"
    );
}

// The day navigation and the editor's own controls wait for a write or for the editor's reload.
export function locked(editor: Editor) {
    return (
        writing(editor) ||
        editor.status === "reloading" ||
        editor.status === "group_revert_previewing"
    );
}

function sending(screen: Screen) {
    return screen.draft?.send.status === "sending";
}

function away(screen: Screen) {
    return screen.draft !== null && screen.draft.day !== screen.day;
}

export function energyUntouched(
    editor: Draft,
): editor is Draft & { preservedEnergyMwh: number } {
    return !editor.energyDirty && editor.preservedEnergyMwh !== undefined;
}

function withAttempt(draft: Draft, attempt: Write | null | undefined): Draft {
    const {
        key,
        unit,
        decimals,
        energy,
        energyDirty,
        preservedEnergyMwh,
        quality,
        opened,
        confirmedDecimal,
        expectedRevision,
        revertEffective,
    } = draft;
    return {
        key,
        unit,
        decimals,
        energy,
        energyDirty,
        ...(preservedEnergyMwh !== undefined && { preservedEnergyMwh }),
        quality,
        opened,
        ...(confirmedDecimal !== undefined && { confirmedDecimal }),
        expectedRevision,
        revertEffective,
        ...(attempt && { attempt }),
    };
}

function values(editor: Exclude<Editor, { status: "closed" }>): Draft {
    return withAttempt(editor, editor.attempt);
}

function contentOf(editor: Draft, action: "set" | "revert") {
    if (action === "set") {
        if (energyUntouched(editor)) {
            return JSON.stringify([
                action,
                "MWh",
                editor.preservedEnergyMwh,
                editor.quality,
            ]);
        }
        const energy = energyValue(editor.energy);
        if (energy === null) return null;
        return JSON.stringify([action, editor.unit, energy, editor.quality]);
    }
    return JSON.stringify([action]);
}

function writeFor(
    row: Interval,
    editor: Draft,
    action: "set" | "revert",
    payload: string,
    confirmImplausible: boolean,
): Write {
    const untouched = action === "set" && energyUntouched(editor);
    const energy = untouched
        ? editor.preservedEnergyMwh
        : energyValue(editor.energy);
    const bounds = {
        starts_at: row.starts_at,
        ends_at: row.ends_at,
        expected_revision_id: editor.expectedRevision,
        action,
    };
    const expectedRevertToken = editor.revertEffective?.token;
    return {
        payload,
        action,
        unit: untouched ? "MWh" : editor.unit,
        displayUnit: editor.unit,
        decimals: editor.decimals,
        confirmImplausible,
        // An edit on this screen is the operator's value; a revert ignores quality and source.
        change:
            action === "set" && energy !== null
                ? {
                      ...bounds,
                      energy,
                      quality: editor.quality,
                      source: "operator",
                  }
                : {
                      ...bounds,
                      quality: "valid",
                      source: "operator",
                      ...(expectedRevertToken !== undefined && {
                          expected_revert_token: expectedRevertToken,
                      }),
                  },
    };
}

export function repeatsAttempt(editor: Draft) {
    const { attempt } = editor;
    return !!attempt && contentOf(editor, attempt.action) === attempt.payload;
}

// The failure of the write that is still outstanding, which a reload or an orphaned editor keeps.
function outstandingIssue(editor: Editor) {
    return editor.status === "failed" &&
        editor.issue !== "invalid_energy" &&
        editor.issue !== "too_many_decimals" &&
        !isThousandsDotIssue(editor.issue) &&
        !editor.issue.read &&
        editor.attempt
        ? editor.issue
        : undefined;
}

// An orphaned editor can send its outstanding write again while the viewer still writes directly.
export function repeatsOrphan(screen: Screen) {
    const { editor } = screen;
    return (
        screen.access === "direct" &&
        editor.status === "orphaned" &&
        !editor.pendingWrite &&
        !!editor.attempt
    );
}

function opened(
    row: Interval,
    item: StagedChange | undefined,
    unit: EnergyUnit,
    decimals: number,
    locale?: string,
): Draft {
    const scale = unit === "kWh" ? 1000 : 1;
    const activeLocale = locale ?? "en";
    let initialEnergy: string;
    let energyDirty: boolean;
    let preservedEnergyMwh: number | undefined;
    if (item?.action === "set") {
        if (item.preservedEnergyMwh !== undefined) {
            initialEnergy = formatEditableStored(
                activeLocale,
                item.preservedEnergyMwh,
                scale,
                decimals,
            );
            energyDirty = false;
            preservedEnergyMwh = item.preservedEnergyMwh;
        } else {
            initialEnergy = formatEditableStored(
                activeLocale,
                item.energy,
                1,
                decimals,
                storageEnergyDecimals(scale),
            );
            energyDirty = true;
            preservedEnergyMwh = undefined;
        }
    } else if (row.effective != null) {
        initialEnergy = formatEditableStored(
            activeLocale,
            row.effective.energy_mwh,
            scale,
            decimals,
        );
        energyDirty = false;
        preservedEnergyMwh = row.effective.energy_mwh;
    } else {
        initialEnergy = "";
        energyDirty = false;
        preservedEnergyMwh = undefined;
    }
    const values = {
        energy: initialEnergy,
        quality:
            item?.action === "set"
                ? item.quality
                : qualityOf(row.observation?.quality),
    };
    return {
        key: intervalKey(row),
        unit,
        decimals,
        ...values,
        energyDirty,
        ...(preservedEnergyMwh !== undefined && { preservedEnergyMwh }),
        opened: values,
        expectedRevision: row.revision_id,
        revertEffective: row.revert_effective,
    };
}

export function editorUnsaved(editor: Editor) {
    return (
        editor.status !== "closed" &&
        (editor.energyDirty ||
            editor.quality !== editor.opened.quality ||
            writing(editor) ||
            !!editor.attempt)
    );
}

export function unsentInput({ draft, editor }: Screen) {
    const send = draft?.send;
    const sent =
        send?.status === "sending" ||
        (send?.status === "failed" && send.error instanceof UnconfirmedError);
    if (draft && !sent) return true;
    if (
        editor.status === "closed" ||
        (!editor.energyDirty && editor.quality === editor.opened.quality)
    )
        return false;
    return ![runningWrite(editor), editor.attempt].some(
        (write) =>
            write?.action === "set" &&
            contentOf(editor, "set") === write.payload,
    );
}

function editingOn(editor: Editor, row: Interval) {
    return (editor.status === "editing" || editor.status === "failed") &&
        editor.key === intervalKey(row)
        ? editor
        : null;
}

// An editor whose day or access ends closes, unless its write still runs or its outcome is still unknown.
function release(editor: Editor, cause: "day_left" | "unavailable"): Editor {
    if (editor.status === "closed") return editor;
    const write = runningWrite(editor);
    const pendingGroup = editor.status === "group_revert_saving";
    if (!write && !pendingGroup && !editor.attempt) return CLOSED;
    const error =
        outstandingIssue(editor)?.error ??
        (editor.status === "orphaned" ? editor.error : undefined);
    return {
        ...values(editor),
        status: "orphaned",
        cause,
        pendingWrite: !!write || pendingGroup,
        ...(write && { write }),
        ...(error !== undefined && { error }),
    };
}

function forget(send: ProposalSend, key: string): ProposalSend {
    return send.status === "failed"
        ? {
              ...send,
              refusals: send.refusals.filter((refusal) => refusal.key !== key),
          }
        : send;
}

function updatedDraft(
    base: Proposal,
    items: StagedChange[],
    key: string,
): Proposal {
    return {
        ...base,
        items,
        send: forget(base.send, key),
        batchPreview: initialBatchPreview(
            items,
            nextAttempt(base.batchPreview),
            base.unit,
        ),
    };
}

function heldKeys(items: readonly StagedChange[], rows: readonly Interval[]) {
    const held = new Set(
        rows.filter((row) => row.pending_request_id != null).map(intervalKey),
    );
    return new Set(
        items.filter((item) => held.has(item.key)).map((item) => item.key),
    );
}

export function reconcileEditor(
    editor: Editor,
    history: History,
    access: Access,
): Editor {
    if (editor.status === "closed" || editor.status === "orphaned")
        return editor;
    const row = history.intervals.find(
        (row) => intervalKey(row) === editor.key,
    );
    if (!row || !canAct(access, row)) {
        const issue = outstandingIssue(editor);
        return {
            ...values(editor),
            status: "orphaned",
            cause:
                access === "propose" && row?.pending_request_id != null
                    ? "held"
                    : "unavailable",
            pendingWrite:
                editor.status === "saving" ||
                editor.status === "group_revert_saving",
            ...(editor.status === "saving" && { write: editor.write }),
            ...(issue && { error: issue.error }),
        };
    }
    if (
        editor.status === "failed" &&
        editor.issue !== "invalid_energy" &&
        editor.issue !== "too_many_decimals" &&
        !isThousandsDotIssue(editor.issue) &&
        editor.issue.read
    )
        return { ...values(editor), status: "editing" };
    if (editor.status !== "reloading") return editor;
    return {
        ...values(editor),
        expectedRevision: row.revision_id,
        revertEffective: row.revert_effective,
        status: "editing",
        reloaded: true,
    };
}

// Whether an access change dropped what the person had prepared: the draft, or an open editor with its values.
export function dropped(before: Screen, after: Screen) {
    return (
        (before.draft !== null && after.draft === null) ||
        (before.editor.status !== "closed" && after.editor.status === "closed")
    );
}

export function reduceScreen(screen: Screen, event: ScreenEvent): Screen {
    const { editor, draft } = screen;
    switch (event.type) {
        case "open": {
            if (
                editor.status !== "closed" ||
                sending(screen) ||
                away(screen) ||
                !canAct(screen.access, event.row)
            )
                return screen;
            const key = intervalKey(event.row);
            const item = draft?.items.find((item) => item.key === key);
            const boundUnit = draft?.unit ?? event.unit;
            const boundDecimals = draft?.decimals ?? event.decimals;
            return {
                ...screen,
                fullDay: screen.fullDay || event.reveal === true,
                editor: {
                    status: "editing",
                    ...opened(
                        event.row,
                        item,
                        boundUnit,
                        boundDecimals,
                        event.locale,
                    ),
                },
            };
        }
        case "change": {
            if (editor.status !== "editing" && editor.status !== "failed")
                return screen;
            const base = values(editor);
            const nextEnergy =
                event.energy !== undefined ? event.energy : base.energy;
            const energyChanged =
                event.energy !== undefined && event.energy !== base.energy;
            const changed: Draft = {
                ...base,
                energy: nextEnergy,
                ...(event.quality !== undefined && { quality: event.quality }),
            };
            if (energyChanged) {
                changed.energyDirty = true;
                delete changed.confirmedDecimal;
                delete changed.preservedEnergyMwh;
            }
            return { ...screen, editor: { ...changed, status: "editing" } };
        }
        case "confirmDecimal": {
            if (editor.status !== "editing" && editor.status !== "failed")
                return screen;
            return {
                ...screen,
                editor: {
                    ...values(editor),
                    confirmedDecimal: event.value,
                    status: "editing",
                },
            };
        }
        case "unitChanged": {
            if (
                editor.status !== "editing" ||
                (editor.unit === event.unit &&
                    editor.decimals === event.decimals) ||
                draft !== null ||
                editor.energyDirty ||
                editor.quality !== editor.opened.quality ||
                editor.attempt
            )
                return screen;
            const converted =
                editor.preservedEnergyMwh !== undefined
                    ? formatEditableStored(
                          event.locale ?? "en",
                          editor.preservedEnergyMwh,
                          event.unit === "kWh" ? 1000 : 1,
                          event.decimals,
                      )
                    : editor.energy;
            const nextDraft: Draft = {
                ...values(editor),
                unit: event.unit,
                decimals: event.decimals,
                energy: converted,
                opened: { ...editor.opened, energy: converted },
            };
            delete nextDraft.confirmedDecimal;
            return {
                ...screen,
                editor: { ...nextDraft, status: "editing" },
            };
        }
        case "cancel":
            if (editor.status === "closed" || locked(editor)) return screen;
            return { ...screen, editor: CLOSED };
        case "stage": {
            const open = editingOn(editor, event.row);
            if (!open || !canStage(event.row, event.action)) return screen;
            const bounds = {
                key: open.key,
                starts_at: event.row.starts_at,
                ends_at: event.row.ends_at,
                expectedRevision: open.expectedRevision,
            };
            let change: StagedChange;
            if (event.action === "set") {
                if (energyUntouched(open)) {
                    change = {
                        ...bounds,
                        action: "set",
                        preservedEnergyMwh: open.preservedEnergyMwh,
                        quality: open.quality,
                    };
                } else {
                    const dotIssue = ambiguousThousandsDot(
                        open.energy,
                        open.unit === "kWh" ? 1000 : 1,
                        open.opened.energy,
                        open.confirmedDecimal,
                        event.locale,
                    );
                    if (dotIssue)
                        return {
                            ...screen,
                            editor: {
                                ...values(open),
                                status: "failed",
                                issue: dotIssue,
                            },
                        };
                    const energy = energyValue(open.energy);
                    if (energy === null)
                        return {
                            ...screen,
                            editor: {
                                ...values(open),
                                status: "failed",
                                issue: "invalid_energy",
                            },
                        };
                    if (!fitsDecimals(open.energy, open.decimals))
                        return {
                            ...screen,
                            editor: {
                                ...values(open),
                                status: "failed",
                                issue: "too_many_decimals",
                            },
                        };
                    change = {
                        ...bounds,
                        action: "set",
                        energy,
                        quality: open.quality,
                    };
                }
            } else {
                change = {
                    ...bounds,
                    action: "revert",
                    revertEffective: open.revertEffective,
                };
            }
            const base = draft ?? {
                day: screen.day,
                unit: open.unit,
                decimals: open.decimals,
                items: [],
                reason: "",
                send: IDLE,
                batchPreview: PREVIEW_IDLE,
            };
            const items = stageChange(base.items, change);
            return {
                ...screen,
                editor: CLOSED,
                draft: updatedDraft(base, items, open.key),
            };
        }
        case "stageGroupRevert": {
            if (
                screen.access !== "propose" ||
                sending(screen) ||
                away(screen) ||
                event.rows.length < 2
            )
                return screen;
            const unit =
                draft?.unit ??
                (editor.status === "editing" || editor.status === "failed"
                    ? editor.unit
                    : null);
            const decimals =
                draft?.decimals ??
                (editor.status === "editing" || editor.status === "failed"
                    ? editor.decimals
                    : null);
            if (unit === null || decimals === null) return screen;
            const stageable = event.rows.filter((r) => canStage(r, "revert"));
            if (stageable.length < 2) return screen;
            const base = draft ?? {
                day: screen.day,
                unit,
                decimals,
                items: [],
                reason: "",
                send: IDLE,
                batchPreview: PREVIEW_IDLE,
            };
            let items = base.items;
            for (const row of stageable) {
                const key = intervalKey(row);
                items = stageChange(items, {
                    key,
                    starts_at: row.starts_at,
                    ends_at: row.ends_at,
                    expectedRevision: row.revision_id,
                    action: "revert",
                    revertEffective: row.revert_effective,
                });
            }
            return {
                ...screen,
                editor: CLOSED,
                draft: {
                    ...base,
                    items,
                    send: base.send.status === "failed" ? IDLE : base.send,
                    batchPreview: initialBatchPreview(
                        items,
                        nextAttempt(base.batchPreview),
                        base.unit,
                    ),
                },
            };
        }
        case "remove": {
            if (!draft || sending(screen)) return screen;
            const items = unstageChange(draft.items, event.key);
            if (items.length === draft.items.length) return screen;
            return {
                ...screen,
                draft: items.length
                    ? updatedDraft(draft, items, event.key)
                    : null,
            };
        }
        case "removeMany": {
            if (!draft || sending(screen) || event.keys.length === 0)
                return screen;
            const removeSet = new Set(event.keys);
            const items = unstageChanges(draft.items, removeSet);
            if (items.length === draft.items.length) return screen;
            let send = draft.send;
            for (const key of removeSet) send = forget(send, key);
            return {
                ...screen,
                draft: items.length
                    ? {
                          ...draft,
                          items,
                          send,
                          batchPreview: initialBatchPreview(
                              items,
                              nextAttempt(draft.batchPreview),
                              draft.unit,
                          ),
                      }
                    : null,
            };
        }
        case "discard":
            if (!draft || sending(screen) || locked(editor)) return screen;
            return { ...screen, draft: null, editor: CLOSED };
        case "reason":
            if (!draft || sending(screen)) return screen;
            return {
                ...screen,
                draft: {
                    ...draft,
                    reason: event.text,
                    send:
                        draft.send.status === "reason_missing"
                            ? IDLE
                            : draft.send,
                },
            };
        case "send":
            if (!draft || !controls(screen, event.rows).send) return screen;
            return {
                ...screen,
                draft: {
                    ...draft,
                    // A new value each time, so a repeated refusal focuses the reason again.
                    send: serverTrim(draft.reason)
                        ? { status: "sending" }
                        : { status: "reason_missing" },
                },
            };
        case "sent":
            if (!sending(screen)) return screen;
            return { ...screen, draft: null, editor: CLOSED };
        case "sendFailed":
            if (!draft || !sending(screen)) return screen;
            return {
                ...screen,
                draft: {
                    ...draft,
                    send: {
                        status: "failed",
                        error: event.error,
                        refusals: event.refusals,
                        fields: {
                            ...event.fields,
                            general: event.fields.general.filter(
                                (text) =>
                                    !(event.error instanceof Error) ||
                                    text !== event.error.message,
                            ),
                        },
                    },
                },
            };
        case "save": {
            const open = editingOn(editor, event.row);
            if (screen.access !== "direct" || !open) return screen;
            if (event.action === "set" && !event.row.can_edit) return screen;
            const untouched = event.action === "set" && energyUntouched(open);
            if (event.action === "set" && !untouched) {
                const dotIssue = ambiguousThousandsDot(
                    open.energy,
                    open.unit === "kWh" ? 1000 : 1,
                    open.opened.energy,
                    open.confirmedDecimal,
                    event.locale,
                );
                if (dotIssue)
                    return {
                        ...screen,
                        editor: {
                            ...values(open),
                            status: "failed",
                            issue: dotIssue,
                        },
                    };
            }
            const payload = contentOf(open, event.action);
            const repeat =
                open.attempt?.payload === payload ? open.attempt : undefined;
            if (event.action === "revert" && !event.row.can_revert && !repeat)
                return screen;
            if (payload === null)
                return {
                    ...screen,
                    editor: {
                        ...values(open),
                        status: "failed",
                        issue: "invalid_energy",
                    },
                };
            if (
                event.action === "set" &&
                !untouched &&
                !fitsDecimals(open.energy, open.decimals)
            )
                return {
                    ...screen,
                    editor: {
                        ...values(open),
                        status: "failed",
                        issue: "too_many_decimals",
                    },
                };
            const write =
                repeat ??
                writeFor(
                    event.row,
                    open,
                    event.action,
                    payload,
                    event.confirmImplausible ?? false,
                );
            return {
                ...screen,
                editor: { ...values(open), status: "saving", write },
            };
        }
        case "repeat":
            if (editor.status !== "orphaned" || !repeatsOrphan(screen))
                return screen;
            return {
                ...screen,
                editor: {
                    ...editor,
                    pendingWrite: true,
                    write: editor.attempt,
                },
            };
        // A running write locks its editor, so its answer always belongs to the editor that runs it.
        case "saved":
            if (!runningWrite(editor)) return screen;
            return { ...screen, editor: CLOSED };
        case "saveFailed": {
            const write = runningWrite(editor);
            if (!write || editor.status === "closed") return screen;
            const attempt = outstandingAfter(
                editor.attempt ?? null,
                write,
                event.error,
            );
            if (editor.status === "orphaned")
                return {
                    ...screen,
                    editor: {
                        ...withAttempt(editor, attempt),
                        status: "orphaned",
                        cause: editor.cause,
                        pendingWrite: false,
                        error: event.error,
                    },
                };
            return {
                ...screen,
                editor: {
                    ...withAttempt(editor, attempt),
                    status: "failed",
                    issue: {
                        error: event.error,
                        implausible: event.implausible,
                        partialHourCoverage: event.partialHourCoverage ?? false,
                        action: write.action,
                    },
                },
            };
        }
        case "groupRevertPreview": {
            if (
                screen.access !== "direct" ||
                (editor.status !== "editing" && editor.status !== "failed") ||
                event.groupRows.length < 2
            )
                return screen;
            return {
                ...screen,
                editor: {
                    ...values(editor),
                    status: "group_revert_previewing",
                    groupRows: event.groupRows,
                },
            };
        }
        case "groupRevertPreviewLoaded": {
            if (editor.status !== "group_revert_previewing") return screen;
            return {
                ...screen,
                editor: {
                    ...values(editor),
                    status: "group_revert_ready",
                    groupRows: editor.groupRows,
                    groupOutcome: event.groupOutcome,
                    groupTokens: event.groupTokens,
                },
            };
        }
        case "groupRevertPreviewFailed": {
            if (editor.status !== "group_revert_previewing") return screen;
            return {
                ...screen,
                editor: {
                    ...values(editor),
                    status: "failed",
                    issue: {
                        error: event.error,
                        implausible: false,
                        partialHourCoverage: false,
                        action: "revert",
                    },
                },
            };
        }
        case "groupRevertConfirm": {
            if (editor.status !== "group_revert_ready") return screen;
            return {
                ...screen,
                editor: {
                    ...values(editor),
                    status: "group_revert_saving",
                    groupRows: editor.groupRows,
                    groupOutcome: editor.groupOutcome,
                    groupTokens: editor.groupTokens,
                },
            };
        }
        case "groupRevertSaved": {
            if (
                editor.status !== "group_revert_saving" &&
                !(
                    editor.status === "orphaned" &&
                    editor.pendingWrite &&
                    !editor.write
                )
            )
                return screen;
            return { ...screen, editor: CLOSED };
        }
        case "groupRevertFailed": {
            if (
                editor.status === "orphaned" &&
                editor.pendingWrite &&
                !editor.write
            )
                return {
                    ...screen,
                    editor: {
                        ...editor,
                        pendingWrite: false,
                        error: event.error,
                    },
                };
            if (editor.status !== "group_revert_saving") return screen;
            return {
                ...screen,
                editor: {
                    ...values(editor),
                    status: "failed",
                    issue: {
                        error: event.error,
                        implausible: false,
                        partialHourCoverage: false,
                        action: "revert",
                    },
                },
            };
        }
        case "reload": {
            if (editor.status !== "editing" && editor.status !== "failed")
                return screen;
            return {
                ...screen,
                editor: { ...values(editor), status: "reloading" },
            };
        }
        case "reloadFailed":
            if (editor.status !== "reloading" || editor.key !== event.key)
                return screen;
            return {
                ...screen,
                editor: {
                    ...values(editor),
                    status: "failed",
                    issue: {
                        error: event.error,
                        implausible: false,
                        read: true,
                    },
                },
            };
        case "previewLoaded": {
            if (
                !draft ||
                draft.batchPreview.status !== "loading" ||
                draft.batchPreview.signature !== event.signature
            )
                return screen;
            return {
                ...screen,
                draft: {
                    ...draft,
                    batchPreview: {
                        status: "ready",
                        signature: event.signature,
                        outcomes: event.outcomes,
                    },
                },
            };
        }
        case "previewFailed": {
            if (
                !draft ||
                draft.batchPreview.status !== "loading" ||
                draft.batchPreview.signature !== event.signature
            )
                return screen;
            return {
                ...screen,
                draft: {
                    ...draft,
                    batchPreview: {
                        status: "failed",
                        signature: event.signature,
                        error: event.error,
                    },
                },
            };
        }
        case "reloadPreview": {
            if (!draft || sending(screen) || !needsBatchPreview(draft.items))
                return screen;
            return {
                ...screen,
                draft: {
                    ...draft,
                    batchPreview: initialBatchPreview(
                        draft.items,
                        nextAttempt(draft.batchPreview),
                        draft.unit,
                    ),
                },
            };
        }
        case "dayShown":
            if (event.day === screen.day) return screen;
            return {
                ...screen,
                day: event.day,
                editor: release(editor, "day_left"),
            };
        case "rowsLoaded": {
            if (event.day !== screen.day) return screen;
            const next = reconcileEditor(editor, event.history, screen.access);
            return next === editor ? screen : { ...screen, editor: next };
        }
        case "accessChanged":
            if (event.access === screen.access) return screen;
            return {
                ...screen,
                access: event.access,
                editor: release(editor, "unavailable"),
                draft: event.access === "propose" ? draft : null,
            };
        case "fullDay":
            if (editor.status !== "closed" || screen.fullDay === event.on)
                return screen;
            return { ...screen, fullDay: event.on };
    }
}

export function controls(
    screen: Screen,
    rows: readonly Interval[] | undefined,
): Controls {
    const { editor, draft } = screen;
    const isAway = away(screen);
    const busy = sending(screen);
    const closed = editor.status === "closed";
    const shown =
        draft && !isAway && rows ? { items: draft.items, rows } : null;
    const held = shown ? heldKeys(shown.items, shown.rows) : new Set<string>();
    const current = new Map(
        (shown?.rows ?? []).map((row) => [intervalKey(row), row]),
    );
    const editable = new Set(
        shown && closed && !busy
            ? shown.items
                  .filter((item) => {
                      const row = current.get(item.key);
                      return (
                          row !== undefined &&
                          (canStage(row, "set") || canStage(row, "revert"))
                      );
                  })
                  .map((item) => item.key)
            : [],
    );
    const open = draft !== null && !busy;
    const previewReady =
        draft === null ||
        !needsBatchPreview(draft.items) ||
        (draft.batchPreview.status === "ready" &&
            draft.batchPreview.signature ===
                batchPreviewSignature(draft.items, draft.unit));
    return {
        dayNav: !locked(editor) && !draft,
        fullDay: closed,
        // An orphaned editor without a running write holds nothing a reload could lose.
        refresh:
            closed || (editor.status === "orphaned" && !editor.pendingWrite),
        rowActions: closed && !busy && !isAway,
        away: isAway,
        held,
        stale: shown
            ? changedSinceStaged(shown.items, shown.rows)
            : new Set<string>(),
        editable,
        remove: open,
        discard: open && !locked(editor),
        reason: open,
        send: open && shown !== null && closed && !held.size && previewReady,
    };
}

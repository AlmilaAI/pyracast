"use client";
import { useTranslations } from "next-intl";
import {
    Fragment,
    useId,
    useEffect,
    useLayoutEffect,
    useRef,
    useState,
} from "react";
import { createPortal } from "react-dom";
import { useAnnounce } from "@/ui/live-region";
import { isCheckedLoss, isPartial } from "@/lib/outages";
import { OutageApproval } from "./outage/outage-approval";
import {
    classifyReturnChange,
    openLossPlacement,
    returnActionKey,
    type OpenLossQuestion,
    type ReturnOutcome,
} from "./outage/loss-placement";
import type { PlantScope } from "@/lib/api";
import { api } from "@/lib/api/client";
import {
    ApiError,
    DisplayError,
    liftedInPlace,
    UnconfirmedError,
} from "@/lib/api/errors";
import type { Loaded } from "@/lib/api/query";
import { fromPlantDay, plantDay, toPlantInput } from "@/lib/format/time";
import { useFormat } from "@/lib/format/use-format";
import { useAttempt } from "@/lib/idempotency";
import { returnOpen } from "@/lib/outage-days";
import type { components } from "@/lib/schema";
import { ActionForm, useWriteErrorMessage, type Submitted } from "@/ui/form";
import { routes } from "@/lib/routes";
import { usePlantUnits } from "@/ui/plant-units";
import { useReceipt } from "@/ui/vocabulary";
import { useWorkspaceCapabilities } from "@/ui/workspace-access";
import {
    ForecastUpdatingReceipt,
    forecastUpdateReceipt,
    LargeUpdateConfirmNotice,
    largeUpdateConfirmation,
    type ForecastUpdateReceipt,
    type LargeUpdateConfirmation,
} from "@/ui/forecast-update-feedback";
import {
    contentOf,
    hasPendingChange,
    repeatsWith,
    staleVersion,
} from "./outage/change";
import type { NamedOutage, OutageRow, OutageChange } from "./outage/model";
import {
    OutageTimeField,
    plantInstant,
    startOfCurrentMinute,
} from "./outage/outage-time";
import { useOutageTitle } from "./outage/outage-title";
import {
    RETURN_DAY_FIELD,
    PartialReturnFields,
    partialReturn,
} from "./outage/return-fields";

export type LossProps = {
    surface: "forecast" | "outages";
    items: OutageRow[];
    scope: PlantScope;
    timezone: string;
    resource: Loaded<components["schemas"]["IncidentPage"]>;
    onChanged: () => Promise<unknown>;
    locked?: boolean;
    onActivity?: (activity: {
        busy: boolean;
        editingId: number | null;
    }) => void;
    slots?: Readonly<Record<number, HTMLDivElement>>;
    returnOutcome: ReturnOutcome | null;
    onReturnOutcome: (outcome: ReturnOutcome | null) => void;
    onStart?: () => void;
};

function focus(control: HTMLElement | null) {
    control?.focus();
}

type ReturnProps = Pick<LossProps, "scope" | "timezone" | "onChanged"> & {
    row: OutageRow;
    direct: boolean;
    close: () => void;
    finish: (outcome?: ReturnOutcome | null) => Promise<void>;
};

function ReturnForm({
    scope,
    timezone,
    row,
    direct,
    close,
    onChanged,
    finish,
}: ReturnProps) {
    const t = useTranslations("OpenLosses");
    const outages = useTranslations("Outages");
    const proposals = useTranslations("ChangeRequests");
    const byDay = isPartial(row.effect);
    const [openedAt] = useState(startOfCurrentMinute);
    const attempt = useAttempt<ReturnType<typeof contentOf>>();
    const [largeUpdate, setLargeUpdate] = useState<{
        impact: LargeUpdateConfirmation;
        key: string;
    } | null>(null);
    const [sending, setSending] = useState(false);
    const container = useRef<HTMLDivElement>(null);
    const focusFirst = (selector: string) =>
        container.current?.querySelector<HTMLElement>(selector)?.focus();
    useEffect(() => {
        focusFirst('input:not([type="hidden"]), button[type="submit"]');
    }, []);
    async function submit(data: FormData): Promise<Submitted> {
        const change = changeOf(data);
        const sent = attempt.next(contentOf(change), largeUpdate?.key);
        setSending(true);
        try {
            const { submitOutageChange } = await import("./outage/submit");
            const { proposal, forecastUpdate } = await submitOutageChange(
                scope,
                change,
                { direct, key: sent.key, confirmLargeUpdate: !!largeUpdate },
            );
            attempt.settle(sent);
            setLargeUpdate(null);
            return () =>
                finish(classifyReturnChange(change, proposal, forecastUpdate));
        } catch (error) {
            attempt.settle(sent, error);
            const impact = largeUpdateConfirmation(error);
            if (impact) {
                setLargeUpdate({ impact, key: sent.key });
                return "held";
            }
            if (error instanceof UnconfirmedError) void onChanged();
            else setLargeUpdate(null);
            if (liftedInPlace(error)) return;
            if (!staleVersion(error, row.id)) throw error;
            return () => finish();
        } finally {
            setSending(false);
        }
    }
    function changeOf(data: FormData): OutageChange {
        if (byDay) return partialReturn(data, row, timezone, t);
        const time = plantInstant(data, "ends_at", timezone, outages);
        if (!time) throw new DisplayError(outages("chooseEndTime"));
        if (Date.parse(time) <= Date.parse(row.starts_at))
            throw new DisplayError(outages("resolutionAfterStart"));
        return { action: "resolve", outage: row, ends_at: time };
    }
    const submitLabel = direct ? outages("save") : proposals("send");
    return (
        <div ref={container}>
            {largeUpdate && (
                <LargeUpdateConfirmNotice
                    impact={largeUpdate.impact}
                    direct={direct}
                    submitLabel={submitLabel}
                    pending={sending}
                    onConfirm={() =>
                        container.current
                            ?.querySelector("form")
                            ?.requestSubmit()
                    }
                    onEditDate={() => {
                        setLargeUpdate(null);
                        focusFirst(
                            byDay ? RETURN_DAY_FIELD : 'input[name="ends_at"]',
                        );
                    }}
                />
            )}
            <ActionForm
                permitted
                success={null}
                variant={largeUpdate ? "secondary" : "primary"}
                submit={submitLabel}
                attempt={
                    attempt.outstanding && {
                        repeats: repeatsWith(
                            (change) => attempt.repeats(contentOf(change)),
                            changeOf,
                        ),
                    }
                }
                onEdit={() => setLargeUpdate(null)}
                onSubmit={submit}
                actions={
                    <button
                        type="button"
                        className="button secondary"
                        onClick={close}
                    >
                        {outages("closeForm")}
                    </button>
                }
            >
                {byDay ? (
                    <PartialReturnFields
                        outage={row}
                        direct={direct}
                        timezone={timezone}
                        suggestedDay={
                            row.open_loss_question === "expected_return"
                                ? row.expected_return_on
                                : row.open_loss_question ===
                                    "meter_contradiction"
                                  ? (row.open_loss_contradiction
                                        ?.suggested_return_on ?? null)
                                  : null
                        }
                    />
                ) : (
                    <OutageTimeField
                        label={t("productionResumedAt")}
                        name="ends_at"
                        timezone={timezone}
                        filledFrom={openedAt}
                        required
                    />
                )}
            </ActionForm>
        </div>
    );
}

type CheckTarget = {
    rowId: number;
    revision: number;
    question: OpenLossQuestion;
};
type CheckFailure = CheckTarget & {
    text: string;
    attempt: number;
};
type AnswerReceipt = {
    id: number;
    outage: NamedOutage;
    answerId: number | null;
    nextAskOn: string;
    forecastUpdate: ForecastUpdateReceipt | null;
    priorData: components["schemas"]["IncidentPage"] | undefined;
};
type LossNotice = {
    rowId: number;
    outage: NamedOutage;
    fromAnswer?: boolean;
};
type LossActivity =
    | { kind: "idle"; updated?: LossNotice }
    | ({ kind: "checking"; retryError?: CheckFailure } & CheckTarget)
    | { kind: "check_failed"; failure: CheckFailure }
    | {
          kind: "confirm_return_all";
          row: OutageRow;
          impact: LargeUpdateConfirmation;
          key: string;
      }
    | { kind: "editing"; row: OutageRow; direct: boolean }
    | { kind: "saving" };

function answerGoverns(rows: OutageRow[], receipt: AnswerReceipt): boolean {
    const current = rows.find((row) => row.id === receipt.id);
    return (
        !!current &&
        current.status === "active" &&
        isCheckedLoss(current.effect) &&
        current.open_loss_question === null &&
        current.open_loss_next_ask_on === receipt.nextAskOn &&
        (receipt.answerId == null ||
            current.open_loss_answer_id === receipt.answerId)
    );
}

const idle = { kind: "idle" } as const;

// The hour being entered outweighs an end the readings gave meanwhile, so its form stays; the list of open losses
// no longer names such a stop, and saving still refuses one that a person ended.
function mayBeEndedFromProduction(
    entered: OutageRow,
    current: OutageRow | undefined,
): boolean {
    return (
        entered.effect === "plant_stopped" &&
        (!current ||
            (current.ended_from_production &&
                current.revision === entered.revision + 1))
    );
}

function useReturnReceipt(
    outcome: ReturnOutcome | null,
    setOutcome: LossProps["onReturnOutcome"],
    items: OutageRow[],
    resource: LossProps["resource"],
    propose: boolean,
    canAttach: (id: number) => boolean,
) {
    const announce = useAnnounce();
    const receipt = useReceipt({ outage: true });
    const t = useTranslations("OpenLosses");
    const titleOf = useOutageTitle();
    const receiptRef = useRef<HTMLParagraphElement>(null);
    const announced = useRef<ReturnOutcome | null>(null);
    const matched =
        outcome?.kind === "proposal" &&
        outcome.status === "pending" &&
        propose &&
        !resource.error &&
        canAttach(outcome.targetId) &&
        items.some(
            (row) =>
                row.id === outcome.targetId &&
                row.pending_return_request_id === outcome.requestId,
        );
    const [attached, setAttached] = useState<ReturnOutcome | null>(null);
    if (matched && attached !== outcome) setAttached(outcome);
    const expired = !matched && outcome !== null && attached === outcome;
    const recorded = outcome?.kind === "direct";
    const resultText =
        outcome &&
        (matched
            ? receipt("pending")
            : t("titledReceipt", {
                  title: titleOf(outcome.outage),
                  receipt: recorded
                      ? t("returnRecorded")
                      : receipt(outcome.status),
              }));
    useLayoutEffect(() => {
        if (expired) {
            setOutcome(null);
            return;
        }
        if (
            !outcome ||
            !resultText ||
            announced.current === outcome ||
            !receiptRef.current
        )
            return;
        announced.current = outcome;
        receiptRef.current.focus();
        announce(resultText);
    }, [announce, outcome, resultText, expired, setOutcome]);
    const result = outcome && !expired && !resource.denied && (
        <p role="status" aria-live="off" tabIndex={-1} ref={receiptRef}>
            {resultText}
        </p>
    );
    return { matched: matched ? outcome.targetId : null, recorded, result };
}

function lossState(
    row: OutageRow,
    since: string,
    t: ReturnType<typeof useTranslations<"OpenLosses">>,
    format: ReturnType<typeof useFormat>,
    units: ReturnType<typeof usePlantUnits>,
    timezone: string,
) {
    if (row.effect === "plant_stopped")
        return t("stoppedState", {
            since: format
                .time(row.starts_at, timezone)
                .replaceAll(" ", "\u00a0"),
        });
    const state =
        row.effect === "stations_out"
            ? t("stationsState", {
                  numbers: row.stations_out.join(", "),
                  count: row.stations_out.length,
                  since,
              })
            : t("panelsState", {
                  panels: format.recordedQuantityScaled(
                      row.available_dc_mw,
                      units.dc_power,
                      units.scale,
                  ),
                  since,
              });
    if (row.open_loss_question !== "expected_return" || !row.expected_return_on)
        return state;
    const day = format.day(row.expected_return_on).replaceAll(" ", "\u00a0");
    return `${state} ${t("expectedReturnState", { day })}`;
}

function contradictionText(
    row: OutageRow,
    t: ReturnType<typeof useTranslations<"OpenLosses">>,
    format: ReturnType<typeof useFormat>,
    units: ReturnType<typeof usePlantUnits>,
    timezone: string,
    today: string,
    includeQuestion: boolean,
): string | null {
    const c = row.open_loss_contradiction;
    if (!c) return null;
    const cDay = toPlantInput(c.starts_at, timezone).slice(0, 10);
    const yesterday = plantDay(timezone, -1);
    const start = format.clock(c.starts_at, timezone);
    const end = format.clock(c.ends_at, timezone);
    const power = format.measuredPower(c.peak_mw, units);
    const produced =
        cDay === yesterday
            ? t("contradictionYesterday", { start, end, power })
            : t("contradictionDay", {
                  day: format
                      .shortDay(cDay, today, "long")
                      .replaceAll(" ", "\u00a0"),
                  start,
                  end,
                  power,
              });
    const stationsOut =
        c.recorded_stations_out_count ?? row.stations_out.length;
    const impossible =
        row.effect === "stations_out"
            ? t("contradictionStationsImpossible", { count: stationsOut })
            : t("contradictionPanelsImpossible", {
                  panels: format.recordedQuantityScaled(
                      row.available_dc_mw,
                      units.dc_power,
                      units.scale,
                  ),
              });
    const ask = !includeQuestion
        ? null
        : row.effect === "stations_out" && row.stations_out.length < stationsOut
          ? t("whichOfTheseBackQuestion", {
                numbers: row.stations_out.join(", "),
                count: row.stations_out.length,
            })
          : row.effect === "stations_out" && row.stations_out.length > 1
            ? t("whichStationsBackQuestion")
            : t("isItBackQuestion");
    return [produced, impossible, ask].filter(Boolean).join(" ");
}

function askedQuestion(row: OutageRow, question: OpenLossQuestion) {
    if (row.effect === "plant_stopped")
        return question === "ran_over"
            ? "countedRunningQuestion"
            : "resumedQuestion";
    if (question === "ran_over") return "countedBackQuestion";
    if (question === "expected_return") return "isItBackQuestion";
    return row.effect === "stations_out"
        ? "stillOutQuestion"
        : "stillSoShortQuestion";
}

function stillLabel(row: OutageRow, question: OpenLossQuestion) {
    if (row.effect === "plant_stopped") return "stillStopped";
    if (question === "meter_contradiction") {
        if (row.effect === "stations_out")
            return row.stations_out.length > 1 ? "noneReturned" : "stillOut";
        return "stillSo";
    }
    if (question === "ran_over") return "stillOut";
    if (question === "expected_return") return "notYet";
    return row.effect === "stations_out" ? "stillOut" : "stillSo";
}

export function OpenLossCheck({
    surface,
    scope,
    timezone,
    resource,
    items,
    onChanged,
    locked,
    onActivity,
    slots,
    returnOutcome: outcome,
    onReturnOutcome: setOutcome,
    onStart,
}: LossProps) {
    const t = useTranslations("OpenLosses");
    const limits = useTranslations("Outages.proposalReasons");
    const titleOf = useOutageTitle();
    const format = useFormat();
    const units = usePlantUnits();
    const { manage: direct, propose } = useWorkspaceCapabilities();
    const announce = useAnnounce();
    const receipt = useReceipt({ outage: true });
    const message = useWriteErrorMessage();
    const heading = useId();
    const returnAllAttempt = useAttempt<ReturnType<typeof contentOf>>();
    const [activity, setActivity] = useState<LossActivity>(idle);
    const [answerReceipt, setAnswerReceipt] = useState<AnswerReceipt | null>(
        null,
    );
    const toggle = useRef<HTMLButtonElement>(null);
    const errorRef = useRef<HTMLParagraphElement>(null);
    const answerRef = useRef<HTMLParagraphElement>(null);
    const announcedAnswer = useRef<AnswerReceipt | null>(null);
    const today = plantDay(timezone);
    const reason = resource.data?.proposal_unavailable_reason;
    const limit = propose && reason === "pending_request_limit";
    const editing = activity.kind === "editing" ? activity : null;
    const confirmingAll =
        activity.kind === "confirm_return_all" ? activity : null;
    const editingId = editing?.row.id ?? confirmingAll?.row.id ?? null;
    const busy =
        activity.kind === "checking" ||
        activity.kind === "saving" ||
        !!editing ||
        !!confirmingAll;
    const failure =
        activity.kind === "check_failed"
            ? activity.failure
            : activity.kind === "checking"
              ? activity.retryError
              : undefined;
    const failureMatches =
        !!failure &&
        !resource.denied &&
        items.some(
            (row) =>
                row.id === failure.rowId &&
                row.revision === failure.revision &&
                row.open_loss_question === failure.question,
        );
    if (activity.kind === "check_failed" && !failureMatches) setActivity(idle);
    if (
        answerReceipt &&
        (outcome ||
            locked ||
            resource.denied ||
            (!resource.error &&
                resource.data &&
                resource.data !== answerReceipt.priorData &&
                !answerGoverns(resource.data.results, answerReceipt)))
    )
        setAnswerReceipt(null);
    if (editing && (!resource.error || resource.denied)) {
        const current = resource.data?.results.find(
            (row) => row.id === editing.row.id,
        );
        const closed =
            !current ||
            current.status !== "active" ||
            !isCheckedLoss(current.effect) ||
            !returnOpen(current) ||
            current.revision !== editing.row.revision;
        if (
            resource.denied ||
            (closed && !mayBeEndedFromProduction(editing.row, current)) ||
            direct !== editing.direct ||
            (propose && (limit || (current && hasPendingChange(current))))
        ) {
            setActivity({
                kind: "idle",
                updated: resource.denied
                    ? undefined
                    : { rowId: editing.row.id, outage: editing.row },
            });
        }
    }
    const answerText = answerReceipt
        ? t("titledReceipt", {
              title: titleOf(answerReceipt.outage),
              receipt: t("answerSaved"),
          })
        : null;
    useLayoutEffect(() => {
        onActivity?.({ busy, editingId });
    }, [busy, editingId, onActivity]);
    useLayoutEffect(
        () => () => onActivity?.({ busy: false, editingId: null }),
        [onActivity],
    );
    useLayoutEffect(() => {
        if (activity.kind === "check_failed") errorRef.current?.focus();
    }, [activity]);
    useLayoutEffect(() => {
        if (
            !answerReceipt ||
            !answerText ||
            announcedAnswer.current === answerReceipt ||
            !answerRef.current
        )
            return;
        announcedAnswer.current = answerReceipt;
        answerRef.current.focus();
        announce(answerText);
    }, [announce, answerReceipt, answerText]);

    function start(next: LossActivity) {
        onStart?.();
        setOutcome(null);
        setAnswerReceipt(null);
        setActivity(next);
    }

    async function finish(result?: ReturnOutcome | null) {
        setAnswerReceipt(null);
        setActivity({ kind: "saving" });
        try {
            await onChanged();
        } finally {
            setOutcome(result ?? null);
            setActivity({
                kind: "idle",
                updated:
                    result || !editing
                        ? undefined
                        : { rowId: editing.row.id, outage: editing.row },
            });
        }
    }
    async function verify(row: OutageRow, question: OpenLossQuestion) {
        if (!direct) return;
        const target: CheckTarget = {
            rowId: row.id,
            revision: row.revision,
            question,
        };
        const retryError = failure?.rowId === row.id ? failure : undefined;
        start({ kind: "checking", ...target, retryError });
        const priorData = resource.data;
        let saved: components["schemas"]["StillOpenOutput"];
        try {
            saved = await api.post(
                "/api/tenants/{tenant_id}/regions/{region_id}/plants/{plant_id}/outages/{incident_id}/still-open/",
                {
                    path: { ...scope, incident_id: row.id },
                    body: {
                        expected_revision: row.revision,
                        question,
                        previous_answer_id: row.open_loss_answer_id,
                    },
                },
            );
        } catch (error) {
            if (liftedInPlace(error)) {
                setActivity(idle);
                return;
            }
            const conflicted = staleVersion(error, row.id);
            if (
                conflicted ||
                (error instanceof ApiError &&
                    error.status === 400 &&
                    error.code === "incident_closed")
            ) {
                try {
                    await onChanged();
                } catch {
                    // Refresh errors surface on the page resource.
                }
                setActivity({
                    kind: "idle",
                    updated: {
                        rowId: row.id,
                        outage: row,
                        fromAnswer: !!conflicted,
                    },
                });
                return;
            }
            if (
                error instanceof ApiError &&
                (error.status === 403 || error.status === 404)
            ) {
                setActivity(idle);
                void onChanged().catch(() => {});
                return;
            }
            if (error instanceof UnconfirmedError)
                void onChanged().catch(() => {});
            setActivity({
                kind: "check_failed",
                failure: {
                    ...target,
                    text:
                        error instanceof UnconfirmedError
                            ? t("unconfirmed", {
                                  action: t(stillLabel(row, question)),
                              })
                            : message(error),
                    attempt: (retryError?.attempt ?? 0) + 1,
                },
            });
            return;
        }
        const nextAskOn = saved.open_loss_next_ask_on;
        try {
            await onChanged();
        } catch {
            // Keep the saved receipt focused if the follow-up read fails.
        } finally {
            if (nextAskOn)
                setAnswerReceipt({
                    id: row.id,
                    outage: saved,
                    answerId: saved.open_loss_answer_id,
                    nextAskOn,
                    forecastUpdate: forecastUpdateReceipt(saved, scope),
                    priorData,
                });
            setActivity(idle);
        }
    }

    async function returnAll(row: OutageRow, confirmed?: { key: string }) {
        if (!direct) return;
        const suggested = row.open_loss_contradiction?.suggested_return_on;
        const ends_at = suggested && fromPlantDay(suggested, timezone);
        if (!ends_at) {
            start({ kind: "editing", row, direct });
            return;
        }
        const change: OutageChange = {
            action: "resolve",
            outage: row,
            ends_at,
        };
        const target: CheckTarget = {
            rowId: row.id,
            revision: row.revision,
            question: "meter_contradiction",
        };
        const retryError = failure?.rowId === row.id ? failure : undefined;
        const sent = returnAllAttempt.next(contentOf(change), confirmed?.key);
        start({ kind: "checking", ...target, retryError });
        try {
            const { submitOutageChange } = await import("./outage/submit");
            const { proposal, forecastUpdate } = await submitOutageChange(
                scope,
                change,
                {
                    direct: true,
                    key: sent.key,
                    confirmLargeUpdate: !!confirmed,
                },
            );
            returnAllAttempt.settle(sent);
            await finish(
                classifyReturnChange(change, proposal, forecastUpdate),
            );
        } catch (error) {
            returnAllAttempt.settle(sent, error);
            const impact = largeUpdateConfirmation(error);
            if (impact) {
                setActivity({
                    kind: "confirm_return_all",
                    row,
                    impact,
                    key: sent.key,
                });
                return;
            }
            if (liftedInPlace(error)) {
                setActivity(idle);
                return;
            }
            if (
                staleVersion(error, row.id) ||
                (error instanceof ApiError &&
                    error.status === 400 &&
                    error.code === "incident_closed")
            ) {
                try {
                    await onChanged();
                } catch {
                    // Refresh errors surface on the page resource.
                }
                setActivity({
                    kind: "idle",
                    updated: {
                        rowId: row.id,
                        outage: row,
                        fromAnswer: true,
                    },
                });
                return;
            }
            if (
                error instanceof ApiError &&
                (error.status === 403 || error.status === 404)
            ) {
                setActivity(idle);
                void onChanged().catch(() => {});
                return;
            }
            if (error instanceof UnconfirmedError)
                void onChanged().catch(() => {});
            setActivity({
                kind: "check_failed",
                failure: {
                    ...target,
                    text:
                        error instanceof UnconfirmedError
                            ? t("unconfirmed", { action: t("allReturned") })
                            : message(error),
                    attempt: (retryError?.attempt ?? 0) + 1,
                },
            });
        }
    }

    const shown = (() => {
        if (!editing || items.some((row) => row.id === editing.row.id))
            return items;
        const rows = resource.data?.results;
        if (!rows) return [...items, editing.row];
        const ids = new Set(items.map((row) => row.id));
        ids.add(editing.row.id);
        const merged = rows.filter((row) => ids.has(row.id));
        return merged.some((row) => row.id === editing.row.id)
            ? merged
            : [...items, editing.row];
    })();
    const updated =
        activity.kind === "idle" && !resource.denied
            ? activity.updated
            : undefined;
    const inCardConflict =
        updated?.fromAnswer &&
        shown.some(
            (row) =>
                row.id === updated.rowId && row.open_loss_question !== null,
        ) &&
        (surface === "forecast" || !!slots?.[updated.rowId])
            ? updated.rowId
            : null;
    const visible =
        shown.length > 0 &&
        (!resource.error ||
            !!editing ||
            failureMatches ||
            activity.kind === "checking");
    const { matched, result } = useReturnReceipt(
        outcome,
        setOutcome,
        items,
        resource,
        propose,
        (id) => surface === "forecast" || !!slots?.[id],
    );
    const forecastUpdate =
        outcome?.kind === "direct"
            ? outcome.forecastUpdate
            : answerReceipt?.forecastUpdate;
    const questions =
        !propose || shown.some((row) => row.pending_return_request_id == null);
    const disabled = locked || busy;
    function renderLossBody(row: OutageRow, inline: boolean) {
        const { upper } = openLossPlacement(row, {
            propose,
            hasCard: inline,
        });
        const active = editing?.row.id === row.id;
        if (!upper && !active) return null;
        const errorId = `${heading}-${row.id}-error`;
        const rowError = failure?.rowId === row.id ? failure : null;
        const due = upper?.kind === "loss" ? upper.question : null;
        const answerable = direct ? due : null;
        const isContradiction =
            due === "meter_contradiction" && !!row.open_loss_contradiction;
        const multiStationContradiction =
            isContradiction &&
            direct &&
            row.effect === "stations_out" &&
            row.stations_out.length > 1;
        // An ended record counts as back, and a meter contradiction states its own full sentence.
        const standsAlone = (!inline && due === "ran_over") || isContradiction;
        const first = toPlantInput(row.starts_at, timezone).slice(0, 10);
        const day = format.day(first).replaceAll(" ", "\u00a0");
        const state =
            upper &&
            !inline &&
            !standsAlone &&
            lossState(row, day, t, format, units, timezone);
        const contradictionBody = isContradiction
            ? contradictionText(row, t, format, units, timezone, today, direct)
            : null;
        const question = isContradiction
            ? contradictionBody
            : answerable &&
              (standsAlone && row.effect === "stations_out"
                  ? t("countedBackStationsQuestion", {
                        numbers: row.open_loss_stations_back.join(", "),
                        count: row.open_loss_stations_back.length,
                    })
                  : t(askedQuestion(row, answerable)));
        const text = isContradiction
            ? (contradictionBody ?? "")
            : [state, question].filter(Boolean).join(" ");
        const canReturn = returnOpen(row);
        const showReturn =
            upper?.kind === "loss" &&
            !upper.returnHeld &&
            canReturn &&
            (direct || (propose && !limit));
        const confirmingRow =
            confirmingAll?.row.id === row.id ? confirmingAll : null;
        if (
            !active &&
            !confirmingRow &&
            upper?.kind === "loss" &&
            !text &&
            !showReturn &&
            !upper.link
        )
            return null;
        return (
            <>
                {!inline && (
                    <h4
                        id={`${heading}-${row.id}`}
                        className={
                            // The sentence below names the stations.
                            text && row.effect === "stations_out"
                                ? "sr-only"
                                : undefined
                        }
                    >
                        {titleOf(row)}
                    </h4>
                )}
                {text && (
                    <p
                        className={
                            question || isContradiction
                                ? "notice warning"
                                : undefined
                        }
                    >
                        {text}
                    </p>
                )}
                {upper?.kind === "waiting_return" &&
                    (matched === row.id ? result : <p>{receipt("pending")}</p>)}
                {upper?.link && (
                    <OutageApproval
                        link={upper.link}
                        tenantId={scope.tenant_id}
                        title={titleOf(row)}
                    />
                )}
                {confirmingRow && (
                    <LargeUpdateConfirmNotice
                        impact={confirmingRow.impact}
                        direct
                        submitLabel={t("allReturned")}
                        pending={false}
                        onConfirm={() =>
                            void returnAll(row, { key: confirmingRow.key })
                        }
                        onEditDate={() =>
                            start({ kind: "editing", row, direct })
                        }
                    />
                )}
                {rowError && (
                    <p
                        key={rowError.attempt}
                        ref={errorRef}
                        id={errorId}
                        role="alert"
                        tabIndex={-1}
                        className="field-error"
                    >
                        {rowError.text}
                    </p>
                )}
                {inCardConflict === row.id && (
                    <p role="status" tabIndex={-1} ref={focus}>
                        {t("recordChanged")}
                    </p>
                )}
                {(answerable || showReturn) && (
                    <div className="button-group">
                        {multiStationContradiction && showReturn && (
                            <>
                                <button
                                    className="button secondary"
                                    type="button"
                                    disabled={disabled}
                                    aria-describedby={
                                        rowError ? errorId : undefined
                                    }
                                    onClick={() => void returnAll(row)}
                                >
                                    {t("allReturned")}
                                </button>
                                <button
                                    ref={active ? toggle : undefined}
                                    className="button secondary"
                                    type="button"
                                    aria-expanded={active}
                                    disabled={disabled}
                                    onClick={() =>
                                        start({
                                            kind: "editing",
                                            row,
                                            direct,
                                        })
                                    }
                                >
                                    {t("chooseStations")}
                                </button>
                            </>
                        )}
                        {answerable && (
                            <button
                                className="button secondary"
                                type="button"
                                disabled={disabled}
                                aria-describedby={
                                    rowError ? errorId : undefined
                                }
                                onClick={() => void verify(row, answerable)}
                            >
                                {t(stillLabel(row, answerable))}
                            </button>
                        )}
                        {showReturn && !multiStationContradiction && (
                            <button
                                ref={active ? toggle : undefined}
                                className="button secondary"
                                type="button"
                                aria-expanded={active}
                                disabled={disabled}
                                onClick={() =>
                                    start({
                                        kind: "editing",
                                        row,
                                        direct,
                                    })
                                }
                            >
                                {t(returnActionKey(row.effect))}
                            </button>
                        )}
                    </div>
                )}
                {active && (
                    <ReturnForm
                        {...{
                            scope,
                            timezone,
                            row: editing.row,
                            direct,
                            onChanged,
                            finish,
                        }}
                        close={() => {
                            const button = toggle.current;
                            setActivity(idle);
                            requestAnimationFrame(() => button?.focus());
                        }}
                    />
                )}
            </>
        );
    }
    const forecastCards =
        surface === "forecast" && visible
            ? shown.flatMap((row) => {
                  const body = renderLossBody(row, false);
                  if (!body) return [];
                  // An open form keeps its card where it is, or a refresh would drop what was typed.
                  const { status } =
                      editing?.row.id === row.id ? editing.row : row;
                  return [
                      {
                          outNow: status === "active",
                          card: (
                              <div
                                  key={row.id}
                                  className="outage-candidate"
                                  role="group"
                                  aria-labelledby={`${heading}-${row.id}`}
                              >
                                  {body}
                              </div>
                          ),
                      },
                  ];
              })
            : [];
    const sections = [
        { id: heading, title: t("heading"), outNow: true },
        { id: `${heading}-ended`, title: t("endedHeading"), outNow: false },
    ]
        .map((section) => ({
            ...section,
            cards: forecastCards
                .filter((item) => item.outNow === section.outNow)
                .map((item) => item.card),
        }))
        .filter((section) => section.cards.length > 0);
    const outagePortals =
        surface === "outages" && visible && slots
            ? shown.flatMap((row) => {
                  const target = slots[row.id];
                  if (!target) return [];
                  const body = renderLossBody(row, true);
                  return body
                      ? [
                            <Fragment key={row.id}>
                                {createPortal(body, target)}
                            </Fragment>,
                        ]
                      : [];
              })
            : [];
    return (
        <>
            {updated && inCardConflict === null && (
                <p role="status" tabIndex={-1} ref={focus}>
                    {t("titledReceipt", {
                        title: titleOf(updated.outage),
                        receipt: t("alreadyUpdated"),
                    })}
                </p>
            )}
            {answerText && !resource.denied && (
                <p role="status" aria-live="off" tabIndex={-1} ref={answerRef}>
                    {answerText}
                </p>
            )}
            {matched == null && result}
            {forecastUpdate && !resource.denied && (
                <ForecastUpdatingReceipt
                    receipt={forecastUpdate}
                    forecast={
                        surface === "outages"
                            ? {
                                  today,
                                  href: (date) =>
                                      routes.plant(
                                          scope.tenant_id,
                                          scope.region_id,
                                          "forecast",
                                          { date },
                                      ),
                              }
                            : undefined
                    }
                />
            )}
            {sections.map((section, index) => (
                <section
                    key={section.id}
                    aria-labelledby={section.id}
                    className="outage-candidates"
                >
                    <h3 id={section.id}>{section.title}</h3>
                    {section.cards}
                    {index === sections.length - 1 && questions && limit && (
                        <p>{limits(reason)}</p>
                    )}
                </section>
            ))}
            {outagePortals}
        </>
    );
}

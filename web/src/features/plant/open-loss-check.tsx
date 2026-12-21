"use client";
import { useTranslations } from "next-intl";
import { useId, useEffect, useLayoutEffect, useRef, useState } from "react";
import { useAnnounce } from "@/ui/live-region";
import { isPartial } from "@/lib/outages";
import { OutageApproval } from "./outage/outage-approval";
import {
    classifyReturnChange,
    openLossPlacement,
    type OpenLossQuestion,
    type ReturnOutcome,
} from "./outage/loss-placement";
import type { PlantScope } from "@/lib/api";
import { api } from "@/lib/api/client";
import {
    ApiError,
    DisplayError,
    liftedInPlace,
    NetworkError,
    UnconfirmedError,
} from "@/lib/api/errors";
import type { Loaded } from "@/lib/api/query";
import { plantDay, toPlantInput } from "@/lib/format/time";
import { useFormat } from "@/lib/format/use-format";
import { dayAfter, partialReturnOpen, plantMidnight } from "@/lib/outage-days";
import type { components } from "@/lib/schema";
import {
    ActionForm,
    Field,
    WriteFailure,
    formText,
    useWriteErrorMessage,
    type Submitted,
} from "@/ui/form";
import { routes } from "@/lib/routes";
import { usePlantUnits } from "@/ui/plant-units";
import { useReceipt } from "@/ui/vocabulary";
import { useWorkspaceCapabilities } from "@/ui/workspace-access";
import {
    ForecastUpdatingReceipt,
    LargeUpdateConfirmNotice,
    largeUpdateConfirmation,
    receiptForecastDate,
    type LargeUpdateConfirmation,
} from "@/ui/forecast-update-feedback";
import { hasPendingChange, staleVersion } from "./outage/change";
import type { OutageRow, OutageChange } from "./outage/model";
import { ProposalReason } from "./outage/proposal-reason";

export type LossProps = {
    surface: "forecast" | "outages";
    items: OutageRow[];
    scope: PlantScope;
    timezone: string;
    resource: Loaded<components["schemas"]["IncidentPage"]>;
    onChanged: () => Promise<unknown>;
    locked?: boolean;
    onActivity?: (activity: { busy: boolean; ownsReadError: boolean }) => void;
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
    first: string;
    today: string;
    close: () => void;
    finish: (outcome?: ReturnOutcome | null) => Promise<void>;
};

function ReturnForm({
    scope,
    timezone,
    row,
    direct,
    first,
    today,
    close,
    onChanged,
    finish,
}: ReturnProps) {
    const t = useTranslations("OpenLosses");
    const [attempt, setAttempt] = useState<{ key: string; payload: string }>();
    const [pendingConfirm, setPendingConfirm] = useState<{
        impact: LargeUpdateConfirmation;
        change: OutageChange;
        key: string;
        value: string;
    } | null>(null);
    const [confirming, setConfirming] = useState(false);
    const [confirmError, setConfirmError] = useState<unknown>(null);
    const dateInput = useRef<HTMLInputElement>(null);
    useEffect(() => {
        dateInput.current?.focus();
    }, []);
    const payload = (data: FormData) =>
        JSON.stringify([formText(data, "ends_at"), formText(data, "reason")]);
    async function sendReturn(
        change: OutageChange,
        key: string,
        value: string,
        confirmLargeUpdate: boolean,
    ): Promise<Submitted> {
        setConfirmError(null);
        try {
            const { submitOutageChange } = await import("./outage/submit");
            const { proposal, forecastUpdate } = await submitOutageChange(
                scope,
                change,
                { direct, key, confirmLargeUpdate },
            );
            setPendingConfirm(null);
            return () =>
                finish(classifyReturnChange(change, proposal, forecastUpdate));
        } catch (error) {
            if (!confirmLargeUpdate) {
                const impact = largeUpdateConfirmation(error);
                if (impact) {
                    setPendingConfirm({ impact, change, key, value });
                    return;
                }
            }
            setPendingConfirm(null);
            if (liftedInPlace(error)) return;
            if (error instanceof UnconfirmedError) {
                setAttempt({ key, payload: value });
                void onChanged();
            }
            if (!staleVersion(error, row.id)) throw error;
            return () => finish();
        }
    }
    async function submit(data: FormData): Promise<Submitted> {
        const invalid = t("invalidReturn");
        const ends_at = plantMidnight(data, "ends_at", timezone, () => invalid);
        if (!ends_at) throw new DisplayError(invalid);
        const value = payload(data);
        const key =
            attempt?.payload === value
                ? attempt.key
                : pendingConfirm?.value === value
                  ? pendingConfirm.key
                  : crypto.randomUUID();
        const change: OutageChange = {
            action: "resolve",
            outage: row,
            ends_at,
            reason: formText(data, "reason"),
        };
        return sendReturn(change, key, value, false);
    }
    async function confirmLarge() {
        if (!pendingConfirm || confirming) return;
        const target = pendingConfirm;
        setConfirming(true);
        try {
            const follow = await sendReturn(
                target.change,
                target.key,
                target.value,
                true,
            );
            await follow?.();
        } catch (error) {
            setConfirmError(error);
        } finally {
            setConfirming(false);
        }
    }
    const minDay = dayAfter(first);
    const submitLabel = t(direct ? "saveReturn" : "sendProposal");
    const defaultReturn =
        row.open_loss_question === "expected_return" &&
        row.expected_return_on &&
        row.expected_return_on >= minDay &&
        row.expected_return_on <= today
            ? row.expected_return_on
            : today;
    return (
        <>
            {confirmError != null && <WriteFailure error={confirmError} />}
            {pendingConfirm && (
                <LargeUpdateConfirmNotice
                    impact={pendingConfirm.impact}
                    direct={direct}
                    submitLabel={submitLabel}
                    pending={confirming}
                    onConfirm={() => void confirmLarge()}
                    onEditDate={() => {
                        setPendingConfirm(null);
                        setConfirmError(null);
                        dateInput.current?.focus();
                    }}
                />
            )}
            <ActionForm
                permitted
                pending={confirming ? "unanswered" : null}
                success={null}
                variant={pendingConfirm ? "secondary" : "primary"}
                submitDisabled={Boolean(pendingConfirm)}
                submit={submitLabel}
                attempt={
                    attempt && {
                        repeats: (data) => attempt.payload === payload(data),
                    }
                }
                onEdit={() => {
                    setPendingConfirm(null);
                    setConfirmError(null);
                }}
                onSubmit={submit}
                actions={
                    <button
                        type="button"
                        className="button secondary"
                        onClick={close}
                    >
                        {t("close")}
                    </button>
                }
            >
                <Field
                    ref={dateInput}
                    label={t("backInServiceOn")}
                    name="ends_at"
                    type="date"
                    defaultValue={defaultReturn}
                    min={minDay}
                    max={today}
                    required
                />
                {!direct && <ProposalReason />}
            </ActionForm>
        </>
    );
}

type CheckTarget = {
    rowId: number;
    revision: number;
    question: OpenLossQuestion;
};
type CheckFailure = CheckTarget & {
    source: "read" | "write";
    text: string;
    updatedAt: number;
    attempt: number;
};
type AnswerReceipt = {
    id: number;
    title: string;
    answerId: number | null;
    nextAskOn: string;
    priorData: components["schemas"]["IncidentPage"] | undefined;
};
type LossNotice = {
    rowId: number;
    title: string;
    fromAnswer?: boolean;
};
type ConfirmedVisit = {
    revision: number;
    question: OpenLossQuestion;
    expectedReturnOn: string | null;
};
type LossActivity =
    | { kind: "idle"; updated?: LossNotice }
    | ({ kind: "checking"; retryError?: CheckFailure } & CheckTarget)
    | { kind: "check_failed"; failure: CheckFailure }
    | { kind: "editing"; row: OutageRow; direct: boolean }
    | { kind: "saving" };

function answerGoverns(rows: OutageRow[], receipt: AnswerReceipt): boolean {
    const current = rows.find((row) => row.id === receipt.id);
    return (
        !!current &&
        current.status === "active" &&
        isPartial(current.effect) &&
        current.open_loss_question === null &&
        current.open_loss_next_ask_on === receipt.nextAskOn &&
        (receipt.answerId == null ||
            current.open_loss_answer_id === receipt.answerId)
    );
}

const idle = { kind: "idle" } as const;

function useReturnReceipt(
    outcome: ReturnOutcome | null,
    setOutcome: LossProps["onReturnOutcome"],
    items: OutageRow[],
    resource: LossProps["resource"],
    propose: boolean,
) {
    const announce = useAnnounce();
    const receipt = useReceipt();
    const t = useTranslations("OpenLosses");
    const receiptRef = useRef<HTMLParagraphElement>(null);
    const announced = useRef<ReturnOutcome | null>(null);
    const matched =
        outcome?.kind === "proposal" &&
        outcome.status === "pending" &&
        propose &&
        !resource.error &&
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
                  title: outcome.title,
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

function formatLossQuestion(
    row: OutageRow,
    questionKind: OpenLossQuestion,
    since: string,
    t: ReturnType<typeof useTranslations<"OpenLosses">>,
    format: ReturnType<typeof useFormat>,
    units: ReturnType<typeof usePlantUnits>,
) {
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
    if (questionKind === "expected_return" && row.expected_return_on)
        return t("expectedReturnQuestion", {
            state,
            day: format.day(row.expected_return_on).replaceAll(" ", "\u00a0"),
        });
    return row.effect === "stations_out"
        ? t("stillOutQuestion", { state })
        : t("stillSoQuestion", { state });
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
    returnOutcome: outcome,
    onReturnOutcome: setOutcome,
    onStart,
}: LossProps) {
    const t = useTranslations("OpenLosses");
    const limits = useTranslations("Outages.proposalReasons");
    const format = useFormat();
    const units = usePlantUnits();
    const { manage: direct, propose } = useWorkspaceCapabilities();
    const announce = useAnnounce();
    const receipt = useReceipt();
    const message = useWriteErrorMessage();
    const heading = useId();
    const [confirmed, setConfirmed] = useState<Record<number, ConfirmedVisit>>(
        {},
    );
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
    const busy =
        activity.kind === "checking" || activity.kind === "saving" || !!editing;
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
    const ownsReadError = failureMatches && failure.source === "read";
    if (
        activity.kind === "check_failed" &&
        (!failureMatches ||
            (activity.failure.source === "read" &&
                !resource.error &&
                resource.updatedAt !== activity.failure.updatedAt))
    )
        setActivity(idle);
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
        if (
            resource.denied ||
            !current ||
            current.status !== "active" ||
            !isPartial(current.effect) ||
            !partialReturnOpen(current.starts_at, timezone, today) ||
            current.revision !== editing.row.revision ||
            direct !== editing.direct ||
            (propose && (limit || hasPendingChange(current)))
        ) {
            setActivity({
                kind: "idle",
                updated: resource.denied
                    ? undefined
                    : { rowId: editing.row.id, title: editing.row.title },
            });
        }
    }
    const answerText = answerReceipt
        ? t("titledReceipt", {
              title: answerReceipt.title,
              receipt: t("answerSaved", {
                  day: format
                      .shortDay(answerReceipt.nextAskOn, today)
                      .replaceAll(" ", "\u00a0"),
              }),
          })
        : null;
    useLayoutEffect(() => {
        onActivity?.({ busy, ownsReadError });
    }, [busy, ownsReadError, onActivity]);
    useLayoutEffect(
        () => () => onActivity?.({ busy: false, ownsReadError: false }),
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

    const answerLabel = (question: OpenLossQuestion) =>
        t(question === "expected_return" ? "notYet" : "stillSo");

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
                        : { rowId: editing.row.id, title: editing.row.title },
            });
        }
    }
    async function verify(row: OutageRow, question: OpenLossQuestion) {
        const target: CheckTarget = {
            rowId: row.id,
            revision: row.revision,
            question,
        };
        const retryError = failure?.rowId === row.id ? failure : undefined;
        start({ kind: "checking", ...target, retryError });
        if (direct) {
            const priorData = resource.data;
            let saved: OutageRow;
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
                            title: row.title,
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
                        source: "write",
                        text:
                            error instanceof UnconfirmedError
                                ? t("unconfirmed", {
                                      action: answerLabel(question),
                                  })
                                : error instanceof NetworkError
                                  ? t("unreachable", {
                                        action: answerLabel(question),
                                    })
                                  : message(error),
                        updatedAt: resource.updatedAt,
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
                        title: saved.title,
                        answerId: saved.open_loss_answer_id,
                        nextAskOn,
                        priorData,
                    });
                setActivity(idle);
            }
            return;
        }
        try {
            const fresh = await resource.reload();
            const current = fresh.results.find((item) => item.id === row.id);
            if (current?.status !== "active" || !isPartial(current.effect)) {
                setActivity({
                    kind: "idle",
                    updated: { rowId: row.id, title: row.title },
                });
                return;
            }
            if (propose && current.pending_return_request_id != null) {
                setActivity(idle);
                return;
            }
            if (
                current.revision !== row.revision ||
                current.open_loss_question !== question ||
                current.expected_return_on !== row.expected_return_on
            ) {
                setActivity({
                    kind: "idle",
                    updated: {
                        rowId: row.id,
                        title: row.title,
                        fromAnswer: true,
                    },
                });
                return;
            }
            setConfirmed((previous) => ({
                ...previous,
                [row.id]: {
                    revision: row.revision,
                    question,
                    expectedReturnOn: row.expected_return_on,
                },
            }));
            setActivity(idle);
        } catch (error) {
            if (
                error instanceof ApiError &&
                (error.status === 403 || error.status === 404)
            ) {
                setActivity(idle);
                return;
            }
            setActivity({
                kind: "check_failed",
                failure: {
                    ...target,
                    source: "read",
                    text:
                        error instanceof NetworkError
                            ? t("unreachable", {
                                  action: answerLabel(question),
                              })
                            : message(error),
                    updatedAt: resource.updatedAt,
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
        updated?.fromAnswer && shown.some((row) => row.id === updated.rowId)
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
    );
    const forecastUpdate =
        outcome?.kind === "direct" ? (outcome.forecastUpdate ?? null) : null;
    const questions =
        !propose || shown.some((row) => row.pending_return_request_id == null);
    const disabled = locked || busy;
    function renderLoss(row: OutageRow) {
        const { upper } = openLossPlacement(row, {
            propose,
            hasCard: surface === "outages",
            timezone,
            today,
        });
        const active = editing?.row.id === row.id;
        if (!upper && !active) return null;
        const titleId = heading + "-" + row.id;
        const errorId = titleId + "-error";
        const rowError = failure?.rowId === row.id ? failure : null;
        const first = toPlantInput(row.starts_at, timezone).slice(0, 10);
        const day = format.day(first).replaceAll(" ", "\u00a0");
        const question =
            upper?.kind === "question"
                ? formatLossQuestion(row, upper.question, day, t, format, units)
                : "";
        const canReturn = partialReturnOpen(row.starts_at, timezone, today);
        const isConfirmed =
            upper?.kind === "question" &&
            confirmed[row.id]?.revision === row.revision &&
            confirmed[row.id]?.question === upper.question &&
            confirmed[row.id]?.expectedReturnOn === row.expected_return_on;
        const showReturn =
            upper?.kind === "question" &&
            !upper.returnHeld &&
            (!canReturn || direct || (propose && !limit));
        return (
            <div
                key={row.id}
                className="outage-candidate"
                role="group"
                aria-labelledby={titleId}
            >
                <h4 id={titleId}>{row.title}</h4>
                {upper?.kind === "waiting_return" ? (
                    matched === row.id ? (
                        result
                    ) : (
                        <p>{receipt("pending")}</p>
                    )
                ) : upper ? (
                    <p>{question}</p>
                ) : null}
                {upper?.link && (
                    <OutageApproval
                        link={upper.link}
                        tenantId={scope.tenant_id}
                        title={row.title}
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
                {isConfirmed && (
                    <p role="status" tabIndex={-1} ref={focus}>
                        {t("stillOpenConfirmed")}
                    </p>
                )}
                {upper?.kind === "question" && (!isConfirmed || showReturn) && (
                    <div className="button-group">
                        {!isConfirmed && (
                            <button
                                className="button secondary"
                                type="button"
                                disabled={
                                    disabled || (ownsReadError && !rowError)
                                }
                                aria-describedby={
                                    rowError ? errorId : undefined
                                }
                                onClick={() => void verify(row, upper.question)}
                            >
                                {answerLabel(upper.question)}
                            </button>
                        )}
                        {showReturn &&
                            (!canReturn ? (
                                <p>{t("returnFromTomorrow")}</p>
                            ) : (
                                <button
                                    ref={active ? toggle : undefined}
                                    className="button"
                                    type="button"
                                    aria-expanded={active}
                                    disabled={disabled || ownsReadError}
                                    onClick={() =>
                                        start({
                                            kind: "editing",
                                            row,
                                            direct,
                                        })
                                    }
                                >
                                    {t(
                                        direct
                                            ? "backInService"
                                            : "proposeReturn",
                                    )}
                                </button>
                            ))}
                    </div>
                )}
                {active && (
                    <ReturnForm
                        {...{
                            scope,
                            timezone,
                            row,
                            direct,
                            first,
                            today,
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
            </div>
        );
    }
    return (
        <>
            {updated && inCardConflict === null && (
                <p role="status" tabIndex={-1} ref={focus}>
                    {t("titledReceipt", {
                        title: updated.title,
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
                    forecastHref={
                        surface === "outages"
                            ? routes.plant(
                                  scope.tenant_id,
                                  scope.region_id,
                                  "forecast",
                                  {
                                      date: receiptForecastDate(
                                          forecastUpdate,
                                          today,
                                      ),
                                  },
                              )
                            : undefined
                    }
                />
            )}
            {visible && (
                <section
                    aria-labelledby={heading}
                    className="outage-candidates"
                >
                    <h3 id={heading}>{t("heading")}</h3>
                    {shown.map(renderLoss)}
                    {questions && limit && surface === "forecast" && (
                        <p>{limits(reason)}</p>
                    )}
                    {questions && propose && (
                        <p className="fine">{t("viewerApprovalHelp")}</p>
                    )}
                </section>
            )}
        </>
    );
}

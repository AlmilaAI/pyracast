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
import { plantDay, toPlantInput } from "@/lib/format/time";
import { useFormat } from "@/lib/format/use-format";
import { dayAfter, plantMidnight, returnOpen } from "@/lib/outage-days";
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
import type { NamedOutage, OutageRow, OutageChange } from "./outage/model";
import {
    OutageTimeField,
    plantInstant,
    startOfCurrentMinute,
} from "./outage/outage-time";
import { useOutageTitle } from "./outage/outage-title";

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
    const outages = useTranslations("Outages");
    const proposals = useTranslations("ChangeRequests");
    const byDay = isPartial(row.effect);
    const [openedAt] = useState(startOfCurrentMinute);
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
    function returnOf(data: FormData): string {
        if (byDay) {
            const invalid = t("invalidReturn");
            const day = plantMidnight(data, "ends_at", timezone, () => invalid);
            if (!day) throw new DisplayError(invalid);
            return day;
        }
        const time = plantInstant(data, "ends_at", timezone, outages);
        if (!time) throw new DisplayError(outages("chooseEndTime"));
        if (Date.parse(time) <= Date.parse(row.starts_at))
            throw new DisplayError(outages("resolutionAfterStart"));
        return time;
    }
    async function submit(data: FormData): Promise<Submitted> {
        const ends_at = returnOf(data);
        const value = formText(data, "ends_at");
        const key =
            attempt?.payload === value ? attempt.key : crypto.randomUUID();
        const change: OutageChange = {
            action: "resolve",
            outage: row,
            ends_at,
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
    const submitLabel = direct ? outages("save") : proposals("send");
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
                        repeats: (data) =>
                            attempt.payload === formText(data, "ends_at"),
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
                        {outages("closeForm")}
                    </button>
                }
            >
                {byDay ? (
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
                ) : (
                    <OutageTimeField
                        ref={dateInput}
                        label={t("productionResumedAt")}
                        name="ends_at"
                        timezone={timezone}
                        filledFrom={openedAt}
                        required
                    />
                )}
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
    text: string;
    attempt: number;
};
type AnswerReceipt = {
    id: number;
    outage: NamedOutage;
    answerId: number | null;
    nextAskOn: string;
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
    const receipt = useReceipt();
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
    question: OpenLossQuestion,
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
    if (question !== "expected_return" || !row.expected_return_on) return state;
    const day = format.day(row.expected_return_on).replaceAll(" ", "\u00a0");
    return `${state} ${t("expectedReturnState", { day })}`;
}

function askedQuestion(row: OutageRow, question: OpenLossQuestion) {
    if (row.effect === "plant_stopped") return "resumedQuestion";
    if (question === "expected_return") return "isItBackQuestion";
    return row.effect === "stations_out"
        ? "stillOutQuestion"
        : "stillSoShortQuestion";
}

function stillLabel(row: OutageRow, question: OpenLossQuestion) {
    if (row.effect === "plant_stopped") return "stillStopped";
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
    const receipt = useReceipt();
    const message = useWriteErrorMessage();
    const heading = useId();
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
    const editingId = editing?.row.id ?? null;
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
            !returnOpen(current, timezone, today) ||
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
                    priorData,
                });
            setActivity(idle);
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
        shown.some((row) => row.id === updated.rowId) &&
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
        outcome?.kind === "direct" ? (outcome.forecastUpdate ?? null) : null;
    const questions =
        !propose || shown.some((row) => row.pending_return_request_id == null);
    const disabled = locked || busy;
    function renderLossBody(row: OutageRow, inline: boolean) {
        const { upper } = openLossPlacement(row, {
            propose,
            hasCard: inline,
            timezone,
            today,
        });
        const active = editing?.row.id === row.id;
        if (!upper && !active) return null;
        const errorId = `${heading}-${row.id}-error`;
        const rowError = failure?.rowId === row.id ? failure : null;
        const first = toPlantInput(row.starts_at, timezone).slice(0, 10);
        const day = format.day(first).replaceAll(" ", "\u00a0");
        const state =
            upper?.kind === "question" &&
            !inline &&
            lossState(row, upper.question, day, t, format, units, timezone);
        const question =
            upper?.kind === "question" &&
            direct &&
            t(askedQuestion(row, upper.question));
        const text = [state, question].filter(Boolean).join(" ");
        const canReturn = returnOpen(row, timezone, today);
        const showAnswer = upper?.kind === "question" && direct;
        const showReturn =
            upper?.kind === "question" &&
            !upper.returnHeld &&
            canReturn &&
            (direct || (propose && !limit));
        const showText =
            !!text &&
            (showAnswer ||
                (!inline && showReturn) ||
                !!rowError ||
                inCardConflict === row.id ||
                (!inline && limit));
        if (
            !active &&
            upper?.kind === "question" &&
            !showText &&
            !showReturn &&
            !upper.link
        )
            return null;
        return (
            <>
                {upper?.kind === "waiting_return" ? (
                    matched === row.id ? (
                        result
                    ) : (
                        <p>{receipt("pending")}</p>
                    )
                ) : showText ? (
                    <p className={question ? "notice warning" : undefined}>
                        {text}
                    </p>
                ) : null}
                {upper?.link && (
                    <OutageApproval
                        link={upper.link}
                        tenantId={scope.tenant_id}
                        title={titleOf(row)}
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
                {(showAnswer || showReturn) && (
                    <div className="button-group">
                        {showAnswer && (
                            <button
                                className="button secondary"
                                type="button"
                                disabled={disabled}
                                aria-describedby={
                                    rowError ? errorId : undefined
                                }
                                onClick={() => void verify(row, upper.question)}
                            >
                                {t(stillLabel(row, upper.question))}
                            </button>
                        )}
                        {showReturn && (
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
                                {t(
                                    row.effect === "plant_stopped"
                                        ? "productionResumed"
                                        : "backInService",
                                )}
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
            </>
        );
    }
    const forecastCards =
        surface === "forecast" && visible
            ? shown.flatMap((row) => {
                  const body = renderLossBody(row, false);
                  if (!body) return [];
                  const titleId = `${heading}-${row.id}`;
                  return [
                      <div
                          key={row.id}
                          className="outage-candidate"
                          role="group"
                          aria-labelledby={titleId}
                      >
                          <h4
                              id={titleId}
                              className={
                                  // The sentence below names the stations.
                                  row.effect === "stations_out"
                                      ? "sr-only"
                                      : undefined
                              }
                          >
                              {titleOf(row)}
                          </h4>
                          {body}
                      </div>,
                  ];
              })
            : [];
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
            {forecastCards.length > 0 && (
                <section
                    aria-labelledby={heading}
                    className="outage-candidates"
                >
                    <h3 id={heading}>{t("heading")}</h3>
                    {forecastCards}
                    {questions && limit && <p>{limits(reason)}</p>}
                </section>
            )}
            {outagePortals}
        </>
    );
}

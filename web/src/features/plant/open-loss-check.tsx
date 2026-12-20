"use client";
import { useTranslations } from "next-intl";
import { useId, useEffect, useLayoutEffect, useRef, useState } from "react";
import { useAnnounce } from "@/ui/live-region";
import { isPartial } from "@/lib/outages";
import { OutageApproval } from "./outage/outage-approval";
import {
    classifyReturnChange,
    openLossPlacement,
    type ReturnOutcome,
} from "./outage/loss-placement";
import type { PlantScope } from "@/lib/api";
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
import { dayAfter, plantMidnight } from "@/lib/outage-days";
import type { components } from "@/lib/schema";
import {
    ActionForm,
    Field,
    WriteFailure,
    formText,
    useErrorMessage,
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
        setConfirmError(null);
        const change: OutageChange = {
            action: "resolve",
            outage: row,
            ends_at,
            reason: formText(data, "reason"),
        };
        try {
            const { submitOutageChange } = await import("./outage/submit");
            const { proposal, forecastUpdate } = await submitOutageChange(
                scope,
                change,
                { direct, key },
            );
            setPendingConfirm(null);
            return () =>
                finish(classifyReturnChange(change, proposal, forecastUpdate));
        } catch (error) {
            const impact = largeUpdateConfirmation(error);
            if (impact) {
                setPendingConfirm({ impact, change, key, value });
                return;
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
    async function confirmLarge() {
        if (!pendingConfirm || confirming) return;
        const target = pendingConfirm;
        setConfirming(true);
        setConfirmError(null);
        try {
            const { submitOutageChange } = await import("./outage/submit");
            const { proposal, forecastUpdate } = await submitOutageChange(
                scope,
                target.change,
                { direct, key: target.key, confirmLargeUpdate: true },
            );
            setPendingConfirm(null);
            await finish(
                classifyReturnChange(target.change, proposal, forecastUpdate),
            );
        } catch (error) {
            setPendingConfirm(null);
            if (liftedInPlace(error)) return;
            if (error instanceof UnconfirmedError) {
                setAttempt({ key: target.key, payload: target.value });
                void onChanged();
            }
            if (staleVersion(error, row.id)) {
                await finish();
                return;
            }
            setConfirmError(error);
        } finally {
            setConfirming(false);
        }
    }
    return (
        <>
            {confirmError != null && <WriteFailure error={confirmError} />}
            {pendingConfirm && (
                <LargeUpdateConfirmNotice
                    impact={pendingConfirm.impact}
                    direct={direct}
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
                submit={t(direct ? "saveReturn" : "sendProposal")}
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
                    defaultValue={today}
                    min={dayAfter(first)}
                    max={today}
                    required
                />
                {!direct && <ProposalReason />}
            </ActionForm>
        </>
    );
}

type CheckTarget = { rowId: number; revision: number };
type CheckFailure = CheckTarget & {
    text: string;
    updatedAt: number;
    attempt: number;
};
type LossActivity =
    | { kind: "idle"; updatedTitle?: string }
    | ({ kind: "checking"; retryError?: CheckFailure } & CheckTarget)
    | { kind: "check_failed"; failure: CheckFailure }
    | { kind: "editing"; row: OutageRow; direct: boolean }
    | { kind: "saving" };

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
    const receipt = useReceipt();
    const message = useErrorMessage();
    const heading = useId();
    const [confirmed, setConfirmed] = useState<Record<number, number>>({});
    const [activity, setActivity] = useState<LossActivity>(idle);
    const toggle = useRef<HTMLButtonElement>(null);
    const errorRef = useRef<HTMLParagraphElement>(null);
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
    const ownsReadError =
        !!failure &&
        !resource.denied &&
        items.some(
            (row) =>
                row.id === failure.rowId && row.revision === failure.revision,
        );
    if (
        activity.kind === "check_failed" &&
        (!ownsReadError ||
            (!resource.error &&
                resource.updatedAt !== activity.failure.updatedAt))
    )
        setActivity(idle);
    if (editing && (!resource.error || resource.denied)) {
        const current = items.find((row) => row.id === editing.row.id);
        if (
            !current ||
            current.revision !== editing.row.revision ||
            direct !== editing.direct ||
            (propose && (limit || hasPendingChange(current)))
        ) {
            setActivity({
                kind: "idle",
                updatedTitle: resource.denied ? undefined : editing.row.title,
            });
        }
    }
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

    function start(next: LossActivity) {
        onStart?.();
        setOutcome(null);
        setActivity(next);
    }

    async function finish(result?: ReturnOutcome | null) {
        setActivity({ kind: "saving" });
        try {
            await onChanged();
        } finally {
            setOutcome(result ?? null);
            setActivity({
                kind: "idle",
                updatedTitle: result ? undefined : editing?.row.title,
            });
        }
    }
    async function verify(row: OutageRow) {
        const target = { rowId: row.id, revision: row.revision };
        const retryError = failure?.rowId === row.id ? failure : undefined;
        start({ kind: "checking", ...target, retryError });
        try {
            const fresh = await resource.reload();
            const current = fresh.results.find((item) => item.id === row.id);
            if (current?.status !== "active" || !isPartial(current.effect)) {
                setActivity({ kind: "idle", updatedTitle: row.title });
                return;
            }
            if (propose && current.pending_return_request_id != null) {
                setActivity(idle);
                return;
            }
            if (current.revision !== row.revision) {
                setActivity({ kind: "idle", updatedTitle: row.title });
                return;
            }
            setConfirmed((previous) => ({
                ...previous,
                [row.id]: row.revision,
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
                    text:
                        error instanceof NetworkError
                            ? t("unreachable")
                            : message(error),
                    updatedAt: resource.updatedAt,
                    attempt: (retryError?.attempt ?? 0) + 1,
                },
            });
        }
    }

    const visible =
        items.length > 0 &&
        (!resource.error ||
            editing ||
            ownsReadError ||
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
        !propose || items.some((row) => row.pending_return_request_id == null);
    const disabled = locked || busy;
    function renderLoss(row: OutageRow) {
        const { upper } = openLossPlacement(row, {
            propose,
            hasCard: surface === "outages",
        });
        if (!upper) return null;
        const titleId = heading + "-" + row.id;
        const errorId = titleId + "-error";
        const rowError = failure?.rowId === row.id ? failure : null;
        const active = editing?.row.id === row.id;
        const first = toPlantInput(row.starts_at, timezone).slice(0, 10);
        const day = format.day(first).replaceAll(" ", "\u00a0");
        const question =
            row.effect === "stations_out"
                ? t("stationsQuestion", {
                      numbers: row.stations_out.join(", "),
                      count: row.stations_out.length,
                      day,
                  })
                : t("panelsQuestion", {
                      panels: format.recordedQuantityScaled(
                          row.available_dc_mw,
                          units.dc_power,
                          units.scale,
                      ),
                      day,
                  });
        return (
            <div
                key={row.id}
                className="outage-candidate"
                role="group"
                aria-labelledby={titleId}
            >
                <h4 id={titleId}>{row.title}</h4>
                {upper.kind === "waiting_return" ? (
                    matched === row.id ? (
                        result
                    ) : (
                        <p>{receipt("pending")}</p>
                    )
                ) : (
                    <p>{question}</p>
                )}
                {upper.link && (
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
                {upper.kind === "question" && (
                    <div className="button-group">
                        {confirmed[row.id] === row.revision ? (
                            <p role="status" tabIndex={-1} ref={focus}>
                                {t("stillOpenConfirmed")}
                            </p>
                        ) : (
                            <button
                                className="button secondary"
                                type="button"
                                disabled={disabled || (!!failure && !rowError)}
                                aria-describedby={
                                    rowError ? errorId : undefined
                                }
                                onClick={() => void verify(row)}
                            >
                                {t("stillSo")}
                            </button>
                        )}
                        {!upper.returnHeld &&
                            (first >= today ? (
                                <p>{t("returnFromTomorrow")}</p>
                            ) : (
                                (direct || (propose && !limit)) && (
                                    <button
                                        ref={active ? toggle : undefined}
                                        className="button"
                                        type="button"
                                        aria-expanded={active}
                                        disabled={disabled || !!failure}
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
                                )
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
            {activity.kind === "idle" &&
                activity.updatedTitle &&
                !resource.denied && (
                    <p role="status" tabIndex={-1} ref={focus}>
                        {t("titledReceipt", {
                            title: activity.updatedTitle,
                            receipt: t("alreadyUpdated"),
                        })}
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
                                  { date: forecastUpdate.first_date },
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
                    {items.map(renderLoss)}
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

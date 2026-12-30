"use client";
import { useTranslations } from "next-intl";
import {
    useCallback,
    useEffect,
    useId,
    useLayoutEffect,
    useMemo,
    useRef,
    useState,
    type FormEvent,
} from "react";
import { api } from "@/lib/api/client";
import { answerLost, ApiError, displayMessage } from "@/lib/api/errors";
import { useFormat } from "@/lib/format/use-format";
import {
    submission,
    useLeaveGuard,
    useSubmissionGuard,
    type Submission,
} from "@/lib/leave-guard";
import { Notice } from "@/ui/ui";
import {
    buildFiledPlanSeed,
    buildFiledPlanSubmission,
    extractConflictCurrent,
    formatDraftTotalMwh,
    hydrateFiledPlanFromStatus,
    statusMatchesSubmission,
    type FiledPlanConfirmInput,
    type FiledPlanHydrationMode,
    type FiledPlanOpenInput,
    type FiledPlanOpenSnapshot,
    type FiledPlanParseError,
    type FiledPlanStatus,
} from "./filed-plan-model";
import styles from "./filed-plan-dialog.module.css";

const filedPlanPath =
    "/api/tenants/{tenant_id}/regions/{region_id}/plants/{plant_id}/filed-plan/";

type LoadState =
    | { status: "loading" }
    | { status: "basis_stale" }
    | { status: "load_error"; message: string }
    | {
          status: "ready";
          mode: FiledPlanHydrationMode;
          expectedRevision: number;
          preservedDeclaredFiledAt: string | null;
          initialValues: string[];
          server: FiledPlanStatus;
      };

type SubmitState =
    | { status: "idle" }
    | {
          status: "saving";
          active: Submission;
          retryOf: FiledPlanConfirmInput | null;
      }
    | { status: "checking"; active: Submission; body: FiledPlanConfirmInput }
    | { status: "error"; message: string }
    | { status: "conflict"; message: string; current: FiledPlanStatus | null }
    | {
          status: "unconfirmed";
          body: FiledPlanConfirmInput;
          checkError?: string;
      };

const ERROR_KEYS: Record<
    FiledPlanParseError,
    "errBlank" | "errNeg" | "errDec" | "errNum"
> = {
    blank: "errBlank",
    negative: "errNeg",
    too_many_decimals: "errDec",
    invalid: "errNum",
};

function serverErrorText(error: unknown, fallback: string): string {
    if (error instanceof ApiError) {
        const fieldText = Object.values(error.fields).filter(Boolean).join(" ");
        if (fieldText && !error.message.includes(fieldText)) {
            return `${error.message} ${fieldText}`;
        }
    }
    return displayMessage(error, fallback);
}

function submitAlertMessage(
    submitState: SubmitState,
    t: ReturnType<typeof useTranslations<"FiledPlan">>,
): string | null {
    if (submitState.status === "error" || submitState.status === "conflict") {
        return submitState.message;
    }
    if (submitState.status === "unconfirmed") {
        return submitState.checkError
            ? `${t("unconfirmed")} ${submitState.checkError}`
            : t("unconfirmed");
    }
    return null;
}

function FiledPlanActions({
    submitStatus,
    busy,
    canSave,
    onLoadCurrent,
    onCheckUnconfirmed,
    onCancel,
    t,
}: {
    submitStatus: SubmitState["status"];
    busy: boolean;
    canSave: boolean;
    onLoadCurrent: () => void;
    onCheckUnconfirmed: () => void;
    onCancel: () => void;
    t: ReturnType<typeof useTranslations<"FiledPlan">>;
}) {
    return (
        <div className={styles.actions}>
            {submitStatus === "conflict" ? (
                <button
                    key="load-current"
                    type="button"
                    className="button"
                    disabled={busy}
                    onClick={onLoadCurrent}
                >
                    {t("loadNow")}
                </button>
            ) : submitStatus === "unconfirmed" ? (
                <>
                    <button
                        key="retry-save"
                        type="submit"
                        className="button"
                        disabled={!canSave}
                    >
                        {t("retrySave")}
                    </button>
                    <button
                        key="check-current"
                        type="button"
                        className="button secondary"
                        disabled={busy}
                        onClick={onCheckUnconfirmed}
                    >
                        {t("checkNow")}
                    </button>
                </>
            ) : (
                <button
                    key="save"
                    type="submit"
                    className="button"
                    aria-busy={busy}
                    disabled={!canSave}
                >
                    {busy ? t("saving") : t("save")}
                </button>
            )}
            <button
                key="cancel"
                type="button"
                className="button secondary"
                disabled={busy}
                onClick={onCancel}
            >
                {t("cancel")}
            </button>
        </div>
    );
}

export function FiledPlanDialog({
    openInput,
    stillEligible,
    basisStale = false,
    onSaved,
    onClose,
}: {
    openInput: FiledPlanOpenInput;
    stillEligible: boolean;
    basisStale?: boolean;
    onSaved: (status: FiledPlanStatus) => void;
    onClose: () => void;
}) {
    const snapshot = useMemo<FiledPlanOpenSnapshot>(() => {
        const { forecast, trial, ...rest } = openInput;
        return {
            ...rest,
            source: buildFiledPlanSeed({
                forecast,
                displayUnits: rest.displayUnits,
                locale: rest.locale,
                trial,
            }),
        };
    }, [openInput]);
    const t = useTranslations("FiledPlan");
    const format = useFormat();
    const id = useId();
    const dialog = useRef<HTMLDialogElement>(null);
    const alertRef = useRef<HTMLDivElement>(null);
    const inputRefs = useRef<(HTMLInputElement | null)[]>([]);
    const mounted = useRef(true);
    const closed = useRef(false);
    const initialLoadStarted = useRef(false);
    const loadSeq = useRef(0);
    const running = useRef(false);

    const [load, setLoad] = useState<LoadState>(() =>
        openInput.staleBasisMismatch
            ? { status: "basis_stale" }
            : { status: "loading" },
    );
    const [values, setValues] = useState<string[]>(() =>
        snapshot.source.hours.map((hour) => hour.value),
    );
    const [fieldErrors, setFieldErrors] = useState<
        Record<number, FiledPlanParseError>
    >({});
    const [submitState, setSubmitState] = useState<SubmitState>({
        status: "idle",
    });

    const busy =
        submitState.status === "saving" || submitState.status === "checking";
    const activeSubmission = busy ? submitState.active : null;
    const hasEdits =
        load.status === "ready" &&
        values.some((value, index) => value !== load.initialValues[index]);
    const unconfirmed = submitState.status === "unconfirmed";

    useSubmissionGuard(activeSubmission);
    useLeaveGuard(hasEdits || unconfirmed);

    useEffect(() => {
        mounted.current = true;
        return () => {
            mounted.current = false;
        };
    }, []);

    useLayoutEffect(() => {
        if (dialog.current && !dialog.current.open) dialog.current.showModal();
    }, []);

    const applyServerStatus = useCallback(
        (server: FiledPlanStatus) => {
            const hydrated = hydrateFiledPlanFromStatus({ server, snapshot });
            setValues(hydrated.values);
            setFieldErrors({});
            setSubmitState({ status: "idle" });
            setLoad({
                status: "ready",
                mode: hydrated.mode,
                expectedRevision: hydrated.expectedRevision,
                preservedDeclaredFiledAt: hydrated.preservedDeclaredFiledAt,
                initialValues: hydrated.values,
                server,
            });
        },
        [snapshot],
    );

    const fetchStatus = useCallback(async () => {
        const seq = ++loadSeq.current;
        setLoad({ status: "loading" });
        setSubmitState({ status: "idle" });
        try {
            const server = await api.get(filedPlanPath, {
                path: snapshot.scope,
                query: { date: snapshot.date },
            });
            if (!mounted.current || loadSeq.current !== seq) return;
            applyServerStatus(server);
        } catch (error) {
            if (!mounted.current || loadSeq.current !== seq) return;
            setLoad({
                status: "load_error",
                message: displayMessage(error, t("loadErr")),
            });
        }
    }, [applyServerStatus, snapshot.date, snapshot.scope, t]);

    useEffect(() => {
        if (initialLoadStarted.current || openInput.staleBasisMismatch) return;
        initialLoadStarted.current = true;
        void fetchStatus();
    }, [fetchStatus, openInput.staleBasisMismatch]);

    useEffect(() => {
        if (
            load.status === "load_error" ||
            load.status === "basis_stale" ||
            submitState.status === "error" ||
            submitState.status === "conflict" ||
            submitState.status === "unconfirmed"
        ) {
            alertRef.current?.focus();
        }
    }, [load.status, submitState]);

    function finishSaved(saved: FiledPlanStatus) {
        if (closed.current) return;
        closed.current = true;
        if (dialog.current?.open) dialog.current.close();
        onSaved(saved);
    }

    function closeWhenIdle() {
        if (closed.current || busy || running.current) return;
        closed.current = true;
        if (dialog.current?.open) dialog.current.close();
        onClose();
    }

    async function sendBody(
        body: FiledPlanConfirmInput,
        retryOf: FiledPlanConfirmInput | null = null,
    ) {
        if (running.current || busy) return;
        const active = submission();
        running.current = true;
        setSubmitState({ status: "saving", active, retryOf });
        try {
            const saved = await api.post(filedPlanPath, {
                path: snapshot.scope,
                body,
            });
            active.confirm();
            if (!mounted.current) return;
            finishSaved(saved);
        } catch (error) {
            active.confirm();
            if (!mounted.current) return;
            if (answerLost(error)) {
                setSubmitState({ status: "unconfirmed", body });
                return;
            }
            const conflictCurrent = extractConflictCurrent(error);
            if (
                error instanceof ApiError &&
                error.status === 409 &&
                error.code === "filed_plan_conflict"
            ) {
                setSubmitState({
                    status: "conflict",
                    message: t("conflict"),
                    current: conflictCurrent,
                });
                return;
            }
            if (retryOf !== null) {
                setSubmitState({
                    status: "unconfirmed",
                    body: retryOf,
                    checkError: serverErrorText(error, t("saveErr")),
                });
                return;
            }
            setSubmitState({
                status: "error",
                message: serverErrorText(error, t("saveErr")),
            });
        } finally {
            running.current = false;
        }
    }

    async function handleSubmit(event: FormEvent<HTMLFormElement>) {
        event.preventDefault();
        if (
            load.status !== "ready" ||
            busy ||
            running.current ||
            !stillEligible ||
            basisStale ||
            submitState.status === "conflict"
        ) {
            return;
        }
        if (submitState.status === "unconfirmed") {
            await sendBody(submitState.body, submitState.body);
            return;
        }
        const built = buildFiledPlanSubmission({
            values,
            snapshot,
            expectedRevision: load.expectedRevision,
            preservedDeclaredFiledAt: load.preservedDeclaredFiledAt,
            mode: load.mode,
        });
        if (!built.ok) {
            setFieldErrors(built.errors);
            inputRefs.current[built.firstInvalidIndex]?.focus();
            return;
        }
        setFieldErrors({});
        await sendBody(built.body);
    }

    async function handleCheckUnconfirmed() {
        if (submitState.status !== "unconfirmed" || busy || running.current) {
            return;
        }
        const pendingBody = submitState.body;
        const active = submission();
        running.current = true;
        setSubmitState({ status: "checking", active, body: pendingBody });
        try {
            const current = await api.get(filedPlanPath, {
                path: snapshot.scope,
                query: { date: snapshot.date },
            });
            active.confirm();
            if (!mounted.current) return;
            if (
                statusMatchesSubmission({
                    server: current,
                    body: pendingBody,
                    expectedBasis: snapshot.measurementBasis,
                })
            ) {
                finishSaved(current);
                return;
            }
            const expectedRevision = pendingBody.expected_revision ?? 0;
            if (
                current.revision !== expectedRevision &&
                !(expectedRevision === 0 && current.status === "none")
            ) {
                setSubmitState({
                    status: "conflict",
                    message: t("conflict"),
                    current,
                });
                return;
            }
            setSubmitState({ status: "idle" });
        } catch (error) {
            active.confirm();
            if (!mounted.current) return;
            setSubmitState({
                status: "unconfirmed",
                body: pendingBody,
                checkError: displayMessage(error, t("loadErr")),
            });
        } finally {
            running.current = false;
        }
    }

    async function handleLoadCurrent() {
        if (busy || running.current) return;
        if (submitState.status === "conflict" && submitState.current) {
            applyServerStatus(submitState.current);
            return;
        }
        await fetchStatus();
    }

    const dayLabel = format.day(snapshot.date);
    const isToday = snapshot.date === snapshot.today;
    const isEdit = load.status === "ready" && load.mode === "edit";
    const sourceLine = isEdit
        ? t("srcSaved")
        : snapshot.source.kind === "trial"
          ? t(isToday ? "srcTrialToday" : "srcTrial", {
                choice: snapshot.source.trialChoiceSummary ?? "",
            })
          : t(isToday ? "srcForecastToday" : "srcForecast");

    const formattedTotal = useMemo(
        () =>
            load.status === "ready"
                ? formatDraftTotalMwh(values, snapshot.locale)
                : null,
        [load.status, snapshot.locale, values],
    );

    const inputsLocked = busy || unconfirmed || !stillEligible || basisStale;
    const canSave =
        load.status === "ready" &&
        stillEligible &&
        !basisStale &&
        !busy &&
        submitState.status !== "conflict";

    const submitAlert = submitAlertMessage(submitState, t);

    return (
        <dialog
            ref={dialog}
            className={styles.dialog}
            aria-labelledby={`${id}-title`}
            aria-describedby={
                load.status === "basis_stale" ? undefined : `${id}-meta`
            }
            onCancel={(event) => {
                event.preventDefault();
                closeWhenIdle();
            }}
            onClose={closeWhenIdle}
        >
            <h2 id={`${id}-title`}>
                {t(isEdit ? "editTitle" : "title", { day: dayLabel })}
            </h2>
            {load.status !== "basis_stale" && (
                <p id={`${id}-meta`} className={styles.meta}>
                    {sourceLine}
                </p>
            )}
            {load.status === "loading" ? (
                <>
                    <p role="status">{t("loading")}</p>
                    <div className={styles.actions}>
                        <button
                            type="button"
                            className="button secondary"
                            onClick={closeWhenIdle}
                        >
                            {t("close")}
                        </button>
                    </div>
                </>
            ) : load.status === "basis_stale" ? (
                <>
                    <div
                        ref={alertRef}
                        tabIndex={-1}
                        className={styles.alert}
                        role="alert"
                    >
                        {t("basisStale")}
                    </div>
                    <div className={styles.actions}>
                        <button
                            type="button"
                            className="button secondary"
                            onClick={closeWhenIdle}
                        >
                            {t("close")}
                        </button>
                    </div>
                </>
            ) : load.status === "load_error" ? (
                <>
                    <div
                        ref={alertRef}
                        tabIndex={-1}
                        className={styles.alert}
                        role="alert"
                    >
                        {load.message}
                    </div>
                    <div className={styles.actions}>
                        <button
                            type="button"
                            className="button"
                            onClick={() => void fetchStatus()}
                        >
                            {t("retry")}
                        </button>
                        <button
                            type="button"
                            className="button secondary"
                            onClick={closeWhenIdle}
                        >
                            {t("close")}
                        </button>
                    </div>
                </>
            ) : (
                <form onSubmit={(event) => void handleSubmit(event)} noValidate>
                    {load.mode === "basis_changed" && (
                        <Notice warning>{t("basisDiff")}</Notice>
                    )}
                    {basisStale ? (
                        <Notice warning>{t("basisStale")}</Notice>
                    ) : (
                        !stillEligible && <Notice>{t("unavailable")}</Notice>
                    )}
                    <div className={styles.grid}>
                        {snapshot.source.hours.map((slot, index) => {
                            const hourText = format.clock(
                                slot.start,
                                snapshot.timezone,
                            );
                            const error = fieldErrors[index];
                            const inputId = `${id}-h-${index}`;
                            const errorId = `${inputId}-err`;
                            return (
                                <div key={slot.start} className={styles.row}>
                                    <label
                                        htmlFor={inputId}
                                        className={styles.hourLabel}
                                    >
                                        {hourText}
                                    </label>
                                    <input
                                        id={inputId}
                                        ref={(element) => {
                                            inputRefs.current[index] = element;
                                        }}
                                        type="text"
                                        inputMode="decimal"
                                        autoComplete="off"
                                        className={styles.input}
                                        aria-label={t("hour", {
                                            hour: hourText,
                                        })}
                                        aria-invalid={error ? true : undefined}
                                        aria-describedby={
                                            error ? errorId : undefined
                                        }
                                        disabled={inputsLocked}
                                        value={values[index] ?? ""}
                                        onChange={(event) => {
                                            const next = event.target.value;
                                            setValues((prev) =>
                                                prev.map((item, idx) =>
                                                    idx === index ? next : item,
                                                ),
                                            );
                                            if (fieldErrors[index]) {
                                                setFieldErrors((prev) => {
                                                    const copy = { ...prev };
                                                    delete copy[index];
                                                    return copy;
                                                });
                                            }
                                            if (submitState.status === "error")
                                                setSubmitState({
                                                    status: "idle",
                                                });
                                        }}
                                    />
                                    {error && (
                                        <p
                                            id={errorId}
                                            className={styles.fieldError}
                                        >
                                            {t(ERROR_KEYS[error])}
                                        </p>
                                    )}
                                </div>
                            );
                        })}
                    </div>
                    {formattedTotal !== null && (
                        <div className={styles.summaryRow}>
                            <span>{t("total", { total: formattedTotal })}</span>
                        </div>
                    )}
                    {submitAlert && (
                        <div
                            ref={alertRef}
                            tabIndex={-1}
                            className={styles.alert}
                            role="alert"
                        >
                            {submitAlert}
                        </div>
                    )}
                    <FiledPlanActions
                        submitStatus={submitState.status}
                        busy={busy}
                        canSave={canSave}
                        onLoadCurrent={() => void handleLoadCurrent()}
                        onCheckUnconfirmed={() => void handleCheckUnconfirmed()}
                        onCancel={closeWhenIdle}
                        t={t}
                    />
                </form>
            )}
        </dialog>
    );
}

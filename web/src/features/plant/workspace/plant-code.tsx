"use client";
import { partialMatchKey, useQueryClient } from "@tanstack/react-query";
import { useTranslations } from "next-intl";
import { type ReactNode, useContext, useEffect, useRef, useState } from "react";
import type { PlantScope } from "@/lib/api";
import { api } from "@/lib/api/client";
import { ApiError, liftedInPlace } from "@/lib/api/errors";
import { keys } from "@/lib/api/keys";
import { cadence, QueryOwner, useApiQuery, type Stored } from "@/lib/api/query";
import { contactEmail } from "@/lib/public-metadata";
import type { components } from "@/lib/schema";
import { normalizeEic } from "@/features/portfolio/eic";
import { EicField } from "@/features/portfolio/plant-configuration-fields";
import {
    FieldErrors,
    formText,
    UnconfirmedTitle,
    useWriteErrorMessage,
} from "@/ui/form";
import { useAnnounce } from "@/ui/live-region";
import { Resource } from "@/ui/resource";
import { Notice } from "@/ui/ui";
import { ContactText } from "../contact-text";
import styles from "./plant-code.module.css";

type PlantCodeOutput = components["schemas"]["PlantCodeOutput"];
type PlantCodeOperationInput = components["schemas"]["PlantCodeOperationInput"];
type FocusTarget = "change" | "remove" | "correct";

type LocalMode =
    | { kind: "idle" }
    | { kind: "changing" }
    | { kind: "confirmingRemove"; code: string; version: string }
    | {
          kind: "correcting";
          proposalId: number;
          state: "not_found" | "needs_review" | "accepted" | "found";
          version: string;
      };

const IDLE: LocalMode = { kind: "idle" };

type WriteState =
    | { status: "idle" }
    | { status: "submitting" }
    | {
          status: "error";
          error: unknown;
          connectRefused: boolean;
          fields: Record<string, string>;
          attempt: number;
      };

const WRITE_IDLE: WriteState = { status: "idle" };

const CODE_PATH =
    "/api/tenants/{tenant_id}/regions/{region_id}/plants/{plant_id}/code/" as const;

function plantLabel(name: string, code: string) {
    return name ? `${name} · ${code}` : code;
}

function shouldPoll(state: PlantCodeOutput | undefined) {
    return (
        state?.proposal.state === "checking" ||
        state?.proposal.state === "accepted"
    );
}

function conflictState(error: unknown): PlantCodeOutput | null {
    if (
        !(error instanceof ApiError) ||
        error.code !== "plant_code_changed" ||
        !error.body ||
        typeof error.body !== "object" ||
        !("current" in error.body)
    )
        return null;
    const current = error.body.current;
    if (
        !current ||
        typeof current !== "object" ||
        !("version" in current) ||
        typeof current.version !== "string" ||
        !("connection" in current) ||
        !("proposal" in current)
    )
        return null;
    return current as PlantCodeOutput;
}

export function PlantCode({ scope }: { scope: PlantScope }) {
    const t = useTranslations("PlantCode");
    const common = useTranslations("Common");
    const announce = useAnnounce();
    const writeErrorMessage = useWriteErrorMessage();
    const client = useQueryClient();
    const owner = useContext(QueryOwner);
    if (owner === undefined)
        throw new Error("Server state needs a signed-in session.");

    const codeQueryKey = keys.request(owner, CODE_PATH, { path: scope });
    const cached = client.getQueryData<Stored<PlantCodeOutput>>(codeQueryKey);
    const cachedData = cached && "value" in cached ? cached.value : undefined;

    const resource = useApiQuery(
        CODE_PATH,
        { path: scope },
        { poll: shouldPoll(cachedData) ? cadence.live : false },
    );

    const [mode, setMode] = useState<LocalMode>(IDLE);
    const [write, setWrite] = useState<WriteState>(WRITE_IDLE);
    const runningRef = useRef(false);
    const attemptRef = useRef(0);
    const previousState = useRef<{ key: string; revision?: number } | null>(
        null,
    );
    const statusLine = useRef<HTMLParagraphElement>(null);
    const returnFocusRef = useRef<FocusTarget | null>(null);
    const panelFocused = useRef(false);
    const panelRef = useRef<HTMLElement>(null);
    const codeInputRef = useRef<HTMLInputElement>(null);

    const data = resource.data;
    const effectiveMode: LocalMode =
        data &&
        mode.kind === "correcting" &&
        data.proposal.state === mode.state &&
        data.version === mode.version &&
        data.proposal.id === mode.proposalId
            ? mode
            : data &&
                data.connection.state === "connected" &&
                data.proposal.state === "none" &&
                (mode.kind === "changing" ||
                    (mode.kind === "confirmingRemove" &&
                        data.connection.code === mode.code &&
                        data.version === mode.version))
              ? mode
              : IDLE;
    if (data && mode !== effectiveMode) setMode(effectiveMode);

    const stateKey = data
        ? `${data.version}:${data.proposal.state === "accepted" && data.proposal.awaits_approval}`
        : undefined;
    const revision =
        data?.connection.state === "connected"
            ? data.connection.revision
            : undefined;
    const waiting = shouldPoll(data);
    useEffect(() => {
        if (stateKey === undefined) return;
        const previous = previousState.current;
        previousState.current = { key: stateKey, revision };
        if (previous && previous.key !== stateKey) {
            const message = statusLine.current?.textContent;
            if (message && (waiting || previous.revision !== revision))
                announce(message);
            const key = keys.request(owner, CODE_PATH, { path: scope });
            void client.invalidateQueries({
                queryKey: keys.workspace(owner, scope.tenant_id),
                predicate: (query) => !partialMatchKey(query.queryKey, key),
            });
        }
    }, [announce, client, stateKey, owner, revision, scope, waiting]);

    useEffect(() => {
        function outside(event: PointerEvent) {
            if (!panelRef.current?.contains(event.target as Node))
                panelFocused.current = false;
        }
        document.addEventListener("pointerdown", outside, true);
        return () => document.removeEventListener("pointerdown", outside, true);
    }, []);

    useEffect(() => {
        if (effectiveMode.kind === "confirmingRemove") {
            returnFocusRef.current = "remove";
            panelRef.current
                ?.querySelector<HTMLElement>('[data-focus="confirm"]')
                ?.focus();
        } else if (effectiveMode.kind !== "idle") {
            codeInputRef.current?.focus();
        }
    }, [effectiveMode.kind]);

    const submitting = write.status === "submitting";
    useEffect(() => {
        const panel = panelRef.current;
        if (!panel || effectiveMode.kind !== "idle" || submitting) return;
        const target = returnFocusRef.current;
        returnFocusRef.current = null;
        const find = (selector: string) =>
            panel.querySelector<HTMLElement>(selector);
        const heading = find("h2");
        if (
            !panelFocused.current ||
            (document.activeElement !== document.body &&
                document.activeElement !== heading)
        )
            return;
        (
            (target && find(`[data-focus="${target}"]`)) ??
            (waiting ? heading : null) ??
            find('[data-focus="correct"],[data-focus="change"]') ??
            find(":is(button,input):enabled") ??
            heading
        )?.focus();
    }, [effectiveMode.kind, stateKey, submitting, waiting]);

    function enterMode(next: LocalMode) {
        setMode(next);
        setWrite(WRITE_IDLE);
    }

    function cancelMode(target: FocusTarget) {
        returnFocusRef.current = target;
        enterMode(IDLE);
    }

    async function applyState(next: PlantCodeOutput) {
        await client.cancelQueries({ queryKey: codeQueryKey, exact: true });
        resource.replace(next);
        setMode(IDLE);
    }

    async function submitOperation(body: PlantCodeOperationInput) {
        if (runningRef.current) return;
        runningRef.current = true;
        setWrite({ status: "submitting" });
        try {
            await applyState(await api.post(CODE_PATH, { path: scope, body }));
            setWrite(WRITE_IDLE);
        } catch (error) {
            const current = conflictState(error);
            if (current) await applyState(current);
            if (!current && liftedInPlace(error)) {
                setWrite(WRITE_IDLE);
            } else {
                setWrite({
                    status: "error",
                    error,
                    connectRefused:
                        body.operation === "connect" &&
                        error instanceof ApiError &&
                        error.status >= 400 &&
                        error.status < 500,
                    fields:
                        !current && error instanceof ApiError
                            ? error.fields
                            : {},
                    attempt: ++attemptRef.current,
                });
            }
        } finally {
            runningRef.current = false;
        }
    }

    const line = (text: ReactNode, status?: boolean) => (
        <p className={styles.line} ref={status ? statusLine : undefined}>
            {text}
        </p>
    );

    function contact(
        key: "held" | "checkWithUs" | "needsReview" | "acceptedApproved",
        code = "",
    ) {
        return <ContactText text={t(key, { code, contact: contactEmail })} />;
    }

    function renderProposeForm(
        version: string,
        cancelTarget: "change" | "correct" | null,
        initial = "",
    ) {
        const cancelable = cancelTarget !== null;
        return (
            <FieldErrors value={write.status === "error" ? write.fields : {}}>
                <form
                    onSubmit={(event) => {
                        event.preventDefault();
                        const code = normalizeEic(
                            formText(new FormData(event.currentTarget), "code"),
                        );
                        if (!code) return;
                        void submitOperation({
                            operation: "propose",
                            expected_version: version,
                            code,
                        });
                    }}
                >
                    <fieldset disabled={submitting}>
                        <EicField
                            key={initial}
                            name="code"
                            initial={initial}
                            required
                            inputRef={cancelable ? codeInputRef : undefined}
                        />
                        <div className="form-footer">
                            <button className="button" type="submit">
                                {submitting
                                    ? common("working")
                                    : t("checkCode")}
                            </button>
                            {cancelable &&
                                actionButton(t("cancel"), () =>
                                    cancelMode(cancelTarget),
                                )}
                        </div>
                    </fieldset>
                </form>
            </FieldErrors>
        );
    }

    function actionButton(
        label: string,
        onClick: () => void,
        focus?: FocusTarget,
        className = "button secondary",
    ) {
        return (
            <button
                type="button"
                className={className}
                disabled={submitting}
                data-focus={focus}
                onClick={onClick}
            >
                {label}
            </button>
        );
    }

    function renderState({ connection, proposal, version }: PlantCodeOutput) {
        const connected = connection.state === "connected";
        const held = connection.state === "held";
        const correcting = effectiveMode.kind === "correcting";
        const matched =
            proposal.state === "found" || proposal.state === "accepted";
        const showCurrent = held
            ? proposal.state !== "none"
            : matched && !correcting;
        const current = connection.state !== "none" && (
            <>
                {line(
                    t(showCurrent ? "currentPlant" : "registeredPlant", {
                        plant: plantLabel(
                            connection.registered_name,
                            connection.code,
                        ),
                    }),
                    connected && proposal.state === "none",
                )}
                {connected &&
                    proposal.state === "accepted" &&
                    line(t("staysOn"))}
                {held && (
                    <Notice>
                        <p className={styles.noticeText}>
                            {showCurrent ? t("stopped") : contact("held")}
                        </p>
                    </Notice>
                )}
            </>
        );

        if (proposal.state !== "none") {
            if (correcting)
                return (
                    <>
                        {current}
                        {renderProposeForm(version, "correct", proposal.code)}
                    </>
                );

            const found = proposal.state === "found";
            const decide = (operation: "connect" | "withdraw") =>
                submitOperation({
                    operation,
                    expected_version: version,
                    proposal_id: proposal.id,
                });
            const code = proposal.code;
            let message: ReactNode;
            switch (proposal.state) {
                case "checking":
                    message = line(
                        t(connected ? "checkingConnected" : "checkingEmpty", {
                            code,
                        }),
                        true,
                    );
                    break;
                case "not_found":
                    message = (
                        <>
                            {line(
                                t(
                                    connected
                                        ? "notFoundConnected"
                                        : "notFoundEmpty",
                                    { code },
                                ),
                            )}
                            {line(contact("checkWithUs"))}
                        </>
                    );
                    break;
                case "needs_review":
                    message = line(contact("needsReview", code));
                    break;
                case "accepted":
                    message = line(
                        proposal.awaits_approval
                            ? t("acceptedPending")
                            : contact("acceptedApproved"),
                        true,
                    );
                    break;
            }
            const progressFirst =
                proposal.state === "accepted" && !connected && !held;
            return (
                <>
                    {current}
                    {progressFirst && message}
                    {matched &&
                        line(
                            t(
                                connected || held
                                    ? "newPlant"
                                    : found
                                      ? "firstFound"
                                      : "registeredPlant",
                                {
                                    plant: plantLabel(
                                        proposal.registered_name,
                                        code,
                                    ),
                                },
                            ),
                        )}
                    {!progressFirst && message}
                    <div className="button-group">
                        {found &&
                            actionButton(
                                submitting
                                    ? common("working")
                                    : t(
                                          connected
                                              ? "switchConnection"
                                              : "connect",
                                      ),
                                () => void decide("connect"),
                                undefined,
                                "button",
                            )}
                        {proposal.state !== "checking" &&
                            actionButton(
                                t("correctCode"),
                                () =>
                                    enterMode({
                                        kind: "correcting",
                                        proposalId: proposal.id,
                                        state: proposal.state,
                                        version,
                                    }),
                                "correct",
                                proposal.state === "not_found"
                                    ? "button"
                                    : "button secondary",
                            )}
                        {actionButton(
                            t("withdraw"),
                            () => void decide("withdraw"),
                        )}
                    </div>
                </>
            );
        }

        if (!connected)
            return (
                <>
                    {current}
                    {renderProposeForm(version, null)}
                </>
            );

        return (
            <>
                {current}
                {effectiveMode.kind === "idle" && (
                    <div className="button-group">
                        {actionButton(
                            t("changeCode"),
                            () => enterMode({ kind: "changing" }),
                            "change",
                        )}
                        {actionButton(
                            t("removeCode"),
                            () =>
                                enterMode({
                                    kind: "confirmingRemove",
                                    code: connection.code,
                                    version,
                                }),
                            "remove",
                        )}
                    </div>
                )}
                {effectiveMode.kind === "changing" &&
                    renderProposeForm(version, "change")}
                {effectiveMode.kind === "confirmingRemove" && (
                    <div
                        className={`notice ${styles.confirm}`}
                        role="region"
                        aria-label={t("removeConfirmLabel")}
                    >
                        <p data-focus="confirm" tabIndex={-1}>
                            {t("removeConfirm")}
                        </p>
                        <div className="button-group">
                            {actionButton(t("cancel"), () =>
                                cancelMode("remove"),
                            )}
                            {actionButton(
                                submitting
                                    ? common("working")
                                    : t("removeCode"),
                                () =>
                                    void submitOperation({
                                        operation: "remove",
                                        code: effectiveMode.code,
                                        expected_version: effectiveMode.version,
                                    }),
                                undefined,
                                "button danger",
                            )}
                        </div>
                    </div>
                )}
            </>
        );
    }

    function renderBody(state: PlantCodeOutput) {
        const showingForm =
            effectiveMode.kind === "correcting" ||
            (state.proposal.state === "none" &&
                (state.connection.state !== "connected" ||
                    effectiveMode.kind === "changing"));
        const error = write.status === "error" ? write : null;
        const errorText = error ? writeErrorMessage(error.error) : null;
        const showAlert =
            error !== null && !(showingForm && error.fields.code === errorText);

        return (
            <>
                {showAlert && (
                    <Notice key={error.attempt} error focus>
                        <UnconfirmedTitle error={error.error} />
                        {error.connectRefused && (
                            <strong>{t("connectRefused")}</strong>
                        )}
                        <p className={styles.noticeText}>{errorText}</p>
                    </Notice>
                )}
                {renderState(state)}
            </>
        );
    }

    return (
        <section
            ref={panelRef}
            className={`panel ${styles.panel}`}
            onFocus={() => {
                panelFocused.current = true;
            }}
            onBlur={(event) => {
                if (
                    event.relatedTarget &&
                    !event.currentTarget.contains(event.relatedTarget)
                )
                    panelFocused.current = false;
            }}
        >
            <h2 tabIndex={-1}>{t("title")}</h2>
            <Resource resource={resource} loading={t("loading")}>
                {renderBody}
            </Resource>
        </section>
    );
}

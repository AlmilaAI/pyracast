"use client";
import { partialMatchKey, useQueryClient } from "@tanstack/react-query";
import { useTranslations } from "next-intl";
import { useContext, useEffect, useRef, useState } from "react";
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
import { Resource } from "@/ui/resource";
import { Notice } from "@/ui/ui";
import styles from "./plant-code.module.css";

type PlantCodeOutput = components["schemas"]["PlantCodeOutput"];
type PlantCodeConnection = components["schemas"]["PlantCodeConnection"];
type PlantCodeOperationInput = components["schemas"]["PlantCodeOperationInput"];
type FocusTarget = "change" | "remove" | "correct";

type LocalMode =
    | { kind: "idle" }
    | { kind: "changing" }
    | { kind: "confirmingRemove"; code: string; version: string }
    | { kind: "correcting"; proposalId: number };

const IDLE: LocalMode = { kind: "idle" };

type WriteState =
    | { status: "idle" }
    | { status: "submitting" }
    | {
          status: "error";
          error: unknown;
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

function connectionSignature(connection: PlantCodeConnection) {
    return connection.state === "none"
        ? "none"
        : `${connection.state}:${connection.code}:${connection.registered_name}:${connection.revision}`;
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
    const prevConnectionRef = useRef<string | undefined>(undefined);
    const returnFocusRef = useRef<FocusTarget | null>(null);
    const confirmFocusedRef = useRef(false);
    const panelRef = useRef<HTMLElement>(null);
    const headingRef = useRef<HTMLHeadingElement>(null);
    const focusRefs = useRef<Record<FocusTarget, HTMLButtonElement | null>>({
        change: null,
        remove: null,
        correct: null,
    });
    const confirmTextRef = useRef<HTMLParagraphElement>(null);
    const codeInputRef = useRef<HTMLInputElement>(null);

    const data = resource.data;
    const effectiveMode: LocalMode =
        data &&
        mode.kind === "correcting" &&
        data.proposal.state === "not_found" &&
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

    const connectionKey = data
        ? connectionSignature(data.connection)
        : undefined;
    useEffect(() => {
        if (connectionKey === undefined) return;
        const previous = prevConnectionRef.current;
        prevConnectionRef.current = connectionKey;
        if (previous !== undefined && previous !== connectionKey) {
            const key = keys.request(owner, CODE_PATH, { path: scope });
            void client.invalidateQueries({
                queryKey: keys.workspace(owner, scope.tenant_id),
                predicate: (query) => !partialMatchKey(query.queryKey, key),
            });
        }
    }, [client, connectionKey, owner, scope]);

    useEffect(() => {
        const hadConfirmFocus = confirmFocusedRef.current;
        confirmFocusedRef.current = false;
        if (effectiveMode.kind === "confirmingRemove") {
            confirmTextRef.current?.focus();
        } else if (
            effectiveMode.kind === "changing" ||
            effectiveMode.kind === "correcting"
        ) {
            codeInputRef.current?.focus();
        } else {
            const target = returnFocusRef.current;
            returnFocusRef.current = null;
            if (
                target ||
                (hadConfirmFocus && document.activeElement === document.body)
            ) {
                (
                    focusRefs.current[target ?? "remove"] ??
                    panelRef.current?.querySelector<HTMLElement>(
                        ":is(button,input):enabled",
                    ) ??
                    headingRef.current
                )?.focus();
            }
        }
    }, [effectiveMode.kind]);

    function enterMode(next: LocalMode) {
        setMode(next);
        setWrite(WRITE_IDLE);
    }

    function cancelMode(target: FocusTarget) {
        returnFocusRef.current = target;
        enterMode(IDLE);
    }

    const refFor =
        (target: FocusTarget) => (node: HTMLButtonElement | null) => {
            focusRefs.current[target] = node;
        };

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

    const submitting = write.status === "submitting";
    const line = (text: string, status?: boolean) => (
        <p className={styles.line} role={status ? "status" : undefined}>
            {text}
        </p>
    );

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
                            {cancelable && (
                                <button
                                    type="button"
                                    className="button secondary"
                                    onClick={() => cancelMode(cancelTarget)}
                                >
                                    {t("cancel")}
                                </button>
                            )}
                        </div>
                    </fieldset>
                </form>
            </FieldErrors>
        );
    }

    function renderState(state: PlantCodeOutput) {
        const { connection, proposal, version } = state;
        const connected = connection.state === "connected";
        const currentPlant =
            connection.state === "none"
                ? ""
                : plantLabel(connection.registered_name, connection.code);
        const connectedLine = connected
            ? line(t("registeredPlant", { plant: currentPlant }))
            : null;
        const switchLines = (nextPlant: string) => (
            <>
                {line(t("currentPlant", { plant: currentPlant }))}
                {line(t("newPlant", { plant: nextPlant }))}
            </>
        );

        if (proposal.state !== "none") {
            const withdrawButton = (
                <button
                    type="button"
                    className="button secondary"
                    disabled={submitting}
                    onClick={() =>
                        void submitOperation({
                            operation: "withdraw",
                            expected_version: version,
                            proposal_id: proposal.id,
                        })
                    }
                >
                    {t("cancel")}
                </button>
            );

            switch (proposal.state) {
                case "checking":
                    return (
                        <>
                            {connectedLine}
                            {line(
                                t(
                                    connected
                                        ? "checkingConnected"
                                        : "checkingEmpty",
                                    { code: proposal.code },
                                ),
                                true,
                            )}
                            <div className="button-group">{withdrawButton}</div>
                        </>
                    );

                case "not_found":
                    if (effectiveMode.kind === "correcting") {
                        return (
                            <>
                                {connectedLine}
                                {renderProposeForm(
                                    version,
                                    "correct",
                                    proposal.code,
                                )}
                            </>
                        );
                    }
                    return (
                        <>
                            {connectedLine}
                            {line(
                                t(
                                    connected
                                        ? "notFoundConnected"
                                        : "notFoundEmpty",
                                    { code: proposal.code },
                                ),
                            )}
                            <div className="button-group">
                                <button
                                    ref={refFor("correct")}
                                    type="button"
                                    className="button"
                                    disabled={submitting}
                                    onClick={() =>
                                        enterMode({
                                            kind: "correcting",
                                            proposalId: proposal.id,
                                        })
                                    }
                                >
                                    {t("correctCode")}
                                </button>
                                {withdrawButton}
                            </div>
                        </>
                    );

                case "needs_review":
                    return (
                        <>
                            {connectedLine}
                            {line(t("needsReview", { code: proposal.code }))}
                            <div className="button-group">{withdrawButton}</div>
                        </>
                    );

                case "found": {
                    const nextPlant = plantLabel(
                        proposal.registered_name,
                        proposal.code,
                    );
                    return (
                        <>
                            {connected
                                ? switchLines(nextPlant)
                                : line(t("firstFound", { plant: nextPlant }))}
                            <div className="button-group">
                                <button
                                    type="button"
                                    className="button"
                                    disabled={submitting}
                                    onClick={() =>
                                        void submitOperation({
                                            operation: "connect",
                                            expected_version: version,
                                            proposal_id: proposal.id,
                                        })
                                    }
                                >
                                    {submitting
                                        ? common("working")
                                        : t(
                                              connected
                                                  ? "switchConnection"
                                                  : "connect",
                                          )}
                                </button>
                                {withdrawButton}
                            </div>
                        </>
                    );
                }

                case "accepted": {
                    const acceptedPlant = plantLabel(
                        proposal.registered_name,
                        proposal.code,
                    );
                    return (
                        <>
                            {connected
                                ? switchLines(acceptedPlant)
                                : line(
                                      t("registeredPlant", {
                                          plant: acceptedPlant,
                                      }),
                                  )}
                            {line(
                                t(
                                    proposal.awaits_approval
                                        ? "acceptedPending"
                                        : "acceptedApproved",
                                ),
                                true,
                            )}
                            <div className="button-group">{withdrawButton}</div>
                        </>
                    );
                }
            }
        }

        if (connection.state === "none")
            return renderProposeForm(version, null);

        if (connection.state === "held") {
            return (
                <>
                    {line(t("registeredPlant", { plant: currentPlant }))}
                    <Notice>
                        <p className={styles.noticeText}>
                            {t("held", { contact: contactEmail })}
                        </p>
                    </Notice>
                    {renderProposeForm(version, null)}
                </>
            );
        }

        return (
            <>
                {connectedLine}
                {effectiveMode.kind === "idle" && (
                    <div className="button-group">
                        <button
                            ref={refFor("change")}
                            type="button"
                            className="button secondary"
                            onClick={() => enterMode({ kind: "changing" })}
                        >
                            {t("changeCode")}
                        </button>
                        <button
                            ref={refFor("remove")}
                            type="button"
                            className="button secondary"
                            onClick={() =>
                                enterMode({
                                    kind: "confirmingRemove",
                                    code: connection.code,
                                    version,
                                })
                            }
                        >
                            {t("removeCode")}
                        </button>
                    </div>
                )}
                {effectiveMode.kind === "changing" &&
                    renderProposeForm(version, "change")}
                {effectiveMode.kind === "confirmingRemove" && (
                    <div
                        className={`notice ${styles.confirm}`}
                        role="region"
                        aria-label={t("removeConfirmLabel")}
                        onFocus={() => {
                            confirmFocusedRef.current = true;
                        }}
                        onBlur={(event) => {
                            if (document.activeElement !== event.target)
                                confirmFocusedRef.current = false;
                        }}
                    >
                        <p ref={confirmTextRef} tabIndex={-1}>
                            {t("removeConfirm")}
                        </p>
                        <div className="button-group">
                            <button
                                type="button"
                                className="button secondary"
                                disabled={submitting}
                                onClick={() => cancelMode("remove")}
                            >
                                {t("cancel")}
                            </button>
                            <button
                                type="button"
                                className="button danger"
                                disabled={submitting}
                                onClick={() =>
                                    void submitOperation({
                                        operation: "remove",
                                        code: effectiveMode.code,
                                        expected_version: effectiveMode.version,
                                    })
                                }
                            >
                                {submitting
                                    ? common("working")
                                    : t("removeCode")}
                            </button>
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
        const errorText =
            write.status === "error" ? writeErrorMessage(write.error) : null;
        const fieldCodeError =
            write.status === "error" ? write.fields.code : undefined;
        const showAlert =
            write.status === "error" &&
            !(showingForm && fieldCodeError && fieldCodeError === errorText);

        return (
            <>
                {showAlert && write.status === "error" && (
                    <Notice key={write.attempt} error focus>
                        <UnconfirmedTitle error={write.error} />
                        <p className={styles.noticeText}>{errorText}</p>
                    </Notice>
                )}
                {renderState(state)}
            </>
        );
    }

    return (
        <section ref={panelRef} className={`panel ${styles.panel}`}>
            <h2 ref={headingRef} tabIndex={-1}>
                {t("title")}
            </h2>
            <Resource resource={resource} loading={t("loading")}>
                {renderBody}
            </Resource>
        </section>
    );
}

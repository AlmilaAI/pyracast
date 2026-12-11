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

type LocalMode =
    { kind: "idle" } | { kind: "changing" } | { kind: "confirmingRemove" };

type WriteState =
    | { status: "idle" }
    | { status: "submitting" }
    | {
          status: "error";
          error: unknown;
          fields: Record<string, string>;
          attempt: number;
      };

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

    const [mode, setMode] = useState<LocalMode>({ kind: "idle" });
    const [write, setWrite] = useState<WriteState>({ status: "idle" });
    const runningRef = useRef(false);
    const attemptRef = useRef(0);
    const prevConnectionRef = useRef<string | undefined>(undefined);
    const returnFocusRef = useRef<"change" | "remove" | null>(null);
    const changeButtonRef = useRef<HTMLButtonElement>(null);
    const removeButtonRef = useRef<HTMLButtonElement>(null);
    const confirmTextRef = useRef<HTMLParagraphElement>(null);
    const codeInputRef = useRef<HTMLInputElement>(null);

    const data = resource.data;
    const effectiveMode: LocalMode =
        data &&
        data.connection.state === "connected" &&
        data.proposal.state === "none"
            ? mode
            : { kind: "idle" };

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
        if (effectiveMode.kind === "confirmingRemove") {
            confirmTextRef.current?.focus();
        } else if (effectiveMode.kind === "changing") {
            codeInputRef.current?.focus();
        } else if (returnFocusRef.current === "remove") {
            returnFocusRef.current = null;
            removeButtonRef.current?.focus();
        } else if (returnFocusRef.current === "change") {
            returnFocusRef.current = null;
            changeButtonRef.current?.focus();
        }
    }, [effectiveMode.kind]);

    async function submitOperation(body: PlantCodeOperationInput) {
        if (runningRef.current) return;
        runningRef.current = true;
        setWrite({ status: "submitting" });
        try {
            const next = await api.post(CODE_PATH, { path: scope, body });
            await client.cancelQueries({ queryKey: codeQueryKey, exact: true });
            resource.replace(next);
            setMode({ kind: "idle" });
            setWrite({ status: "idle" });
        } catch (error) {
            const current = conflictState(error);
            if (current) {
                await client.cancelQueries({
                    queryKey: codeQueryKey,
                    exact: true,
                });
                resource.replace(current);
                setMode({ kind: "idle" });
                setWrite({
                    status: "error",
                    error,
                    fields: {},
                    attempt: ++attemptRef.current,
                });
            } else if (liftedInPlace(error)) {
                setWrite({ status: "idle" });
            } else {
                setWrite({
                    status: "error",
                    error,
                    fields: error instanceof ApiError ? error.fields : {},
                    attempt: ++attemptRef.current,
                });
            }
        } finally {
            runningRef.current = false;
        }
    }

    const submitting = write.status === "submitting";

    function renderProposeForm(version: string, cancelable: boolean) {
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
                            name="code"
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
                                    onClick={() => {
                                        returnFocusRef.current = "change";
                                        setMode({ kind: "idle" });
                                        setWrite({ status: "idle" });
                                    }}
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

    function renderBody(state: PlantCodeOutput) {
        const { connection, proposal, version } = state;
        const connected = connection.state === "connected";
        const showingForm =
            proposal.state === "none" &&
            (!connected || effectiveMode.kind === "changing");
        const errorText =
            write.status === "error" ? writeErrorMessage(write.error) : null;
        const fieldCodeError =
            write.status === "error" ? write.fields.code : undefined;
        const showAlert =
            write.status === "error" &&
            !(showingForm && fieldCodeError && fieldCodeError === errorText);

        const alert =
            showAlert && write.status === "error" ? (
                <Notice key={write.attempt} error focus>
                    <UnconfirmedTitle error={write.error} />
                    <p className={styles.noticeText}>{errorText}</p>
                </Notice>
            ) : null;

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
                            {alert}
                            <p className={styles.line} role="status">
                                {t(
                                    connected
                                        ? "checkingConnected"
                                        : "checkingEmpty",
                                )}
                            </p>
                            <div className="button-group">{withdrawButton}</div>
                        </>
                    );

                case "not_found":
                    return (
                        <>
                            {alert}
                            <p className={styles.line}>
                                {t(
                                    connected
                                        ? "notFoundConnected"
                                        : "notFoundEmpty",
                                )}
                            </p>
                            <div className="button-group">{withdrawButton}</div>
                        </>
                    );

                case "needs_review":
                    return (
                        <>
                            {alert}
                            <p className={styles.line}>{t("needsReview")}</p>
                            <div className="button-group">{withdrawButton}</div>
                        </>
                    );

                case "found": {
                    const nextPlant = plantLabel(
                        proposal.registered_name,
                        proposal.code,
                    );
                    const connectButton = (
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
                                : t(connected ? "switchConnection" : "connect")}
                        </button>
                    );
                    if (connected) {
                        const currentPlant = plantLabel(
                            connection.registered_name,
                            connection.code,
                        );
                        return (
                            <>
                                {alert}
                                <p className={styles.line}>
                                    {t("currentPlant", { plant: currentPlant })}
                                </p>
                                <p className={styles.line}>
                                    {t("newPlant", { plant: nextPlant })}
                                </p>
                                <div className="button-group">
                                    {connectButton}
                                    {withdrawButton}
                                </div>
                            </>
                        );
                    }
                    return (
                        <>
                            {alert}
                            <p className={styles.line}>
                                {t("firstFound", { plant: nextPlant })}
                            </p>
                            <div className="button-group">
                                {connectButton}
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
                            {alert}
                            {proposal.awaits_approval && connected ? (
                                <>
                                    <p className={styles.line}>
                                        {t("currentPlant", {
                                            plant: plantLabel(
                                                connection.registered_name,
                                                connection.code,
                                            ),
                                        })}
                                    </p>
                                    <p className={styles.line}>
                                        {t("newPlant", {
                                            plant: acceptedPlant,
                                        })}
                                    </p>
                                </>
                            ) : (
                                <p className={styles.line}>
                                    {t("registeredPlant", {
                                        plant: acceptedPlant,
                                    })}
                                </p>
                            )}
                            <p className={styles.line} role="status">
                                {t(
                                    proposal.awaits_approval
                                        ? "acceptedPending"
                                        : "acceptedApproved",
                                )}
                            </p>
                            <div className="button-group">{withdrawButton}</div>
                        </>
                    );
                }
            }
        }

        if (connection.state === "none") {
            return (
                <>
                    {alert}
                    {renderProposeForm(version, false)}
                </>
            );
        }

        const currentPlant = plantLabel(
            connection.registered_name,
            connection.code,
        );

        if (connection.state === "held") {
            return (
                <>
                    {alert}
                    <p className={styles.line}>
                        {t("registeredPlant", { plant: currentPlant })}
                    </p>
                    <Notice>
                        <p className={styles.noticeText}>
                            {t("held", { contact: contactEmail })}
                        </p>
                    </Notice>
                    {renderProposeForm(version, false)}
                </>
            );
        }

        return (
            <>
                {alert}
                <p className={styles.line}>
                    {t("registeredPlant", { plant: currentPlant })}
                </p>
                {effectiveMode.kind === "idle" && (
                    <div className="button-group">
                        <button
                            ref={changeButtonRef}
                            type="button"
                            className="button secondary"
                            onClick={() => {
                                setMode({ kind: "changing" });
                                setWrite({ status: "idle" });
                            }}
                        >
                            {t("changeCode")}
                        </button>
                        <button
                            ref={removeButtonRef}
                            type="button"
                            className="button secondary"
                            onClick={() => {
                                setMode({ kind: "confirmingRemove" });
                                setWrite({ status: "idle" });
                            }}
                        >
                            {t("removeCode")}
                        </button>
                    </div>
                )}
                {effectiveMode.kind === "changing" &&
                    renderProposeForm(version, true)}
                {effectiveMode.kind === "confirmingRemove" && (
                    <div
                        className={`notice ${styles.confirm}`}
                        role="region"
                        aria-label={t("removeConfirmLabel")}
                    >
                        <p ref={confirmTextRef} tabIndex={-1}>
                            {t("removeConfirm")}
                        </p>
                        <div className="button-group">
                            <button
                                type="button"
                                className="button secondary"
                                disabled={submitting}
                                onClick={() => {
                                    returnFocusRef.current = "remove";
                                    setMode({ kind: "idle" });
                                    setWrite({ status: "idle" });
                                }}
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
                                        code: connection.code,
                                        expected_version: version,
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

    return (
        <section className={`panel ${styles.panel}`}>
            <h2>{t("title")}</h2>
            <Resource resource={resource} loading={t("loading")}>
                {renderBody}
            </Resource>
        </section>
    );
}

"use client";
import { partialMatchKey, useQueryClient } from "@tanstack/react-query";
import { useTranslations } from "next-intl";
import { DecisionTarget } from "../decision-target";
import { type ReactNode, useEffect, useId, useRef, useState } from "react";
import type { PlantScope } from "@/lib/api";
import { api } from "@/lib/api/client";
import { ApiError, liftedInPlace } from "@/lib/api/errors";
import { keys } from "@/lib/api/keys";
import { cadence, useApiQuery, useOwner, type Stored } from "@/lib/api/query";
import { contactEmail } from "@/lib/public-metadata";
import { focusFragmentTarget, revealElement } from "@/lib/on-demand";
import type { components } from "@/lib/schema";
import { normalizeEic } from "@/features/portfolio/eic";
import { PlantCodeEntry } from "@/features/portfolio/plant-code-entry";
import {
    FieldErrors,
    formText,
    UnconfirmedTitle,
    useWriteErrorMessage,
} from "@/ui/form";
import { useAnnounce } from "@/ui/live-region";
import { Resource } from "@/ui/resource";
import { Notice } from "@/ui/ui";
import { ContactText } from "@/ui/contact-email";
import styles from "./plant-code.module.css";

type PlantCodeOutput = components["schemas"]["PlantCodeOutput"];
type PlantCodeOperationInput = components["schemas"]["PlantCodeOperationInput"];
type FocusTarget = "change" | "remove" | "correct";

type LocalMode =
    | { kind: "idle" }
    | { kind: "changing" }
    | { kind: "confirmingRemove"; code: string; version: string }
    | { kind: "correcting"; version: string };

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

export function PlantCode({
    scope,
    plantName,
    onlyWhenUsed,
}: {
    scope: PlantScope;
    plantName: string;
    onlyWhenUsed: boolean;
}) {
    const removeTitleId = useId();
    const removeDescId = useId();
    const t = useTranslations("PlantCode");
    const common = useTranslations("Common");
    const announce = useAnnounce();
    const writeErrorMessage = useWriteErrorMessage();
    const client = useQueryClient();
    const owner = useOwner();

    const codeQueryKey = keys.request(owner, CODE_PATH, { path: scope });
    const cached = client.getQueryData<Stored<PlantCodeOutput>>(codeQueryKey);
    const cachedData = cached && "value" in cached ? cached.value : undefined;

    const resource = useApiQuery(
        CODE_PATH,
        { path: scope },
        { poll: shouldPoll(cachedData) ? cadence.live : false },
    );

    const [used, setUsed] = useState(false);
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
    const fragmentFocused = useRef(false);

    const data = resource.data;
    if (
        !used &&
        data &&
        (data.connection.state !== "none" || data.proposal.state !== "none")
    )
        setUsed(true);
    const effectiveMode: LocalMode =
        mode.kind === "correcting" && data?.version === mode.version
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

    const stateKey = data?.version;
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
        if (fragmentFocused.current || resource.loading) return;
        if (window.location.hash !== "#plant-code") return;
        const focused = codeInputRef.current
            ? revealElement(codeInputRef.current, "center")
            : focusFragmentTarget("plant-code");
        if (focused) fragmentFocused.current = true;
    }, [resource.loading, stateKey]);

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
            codeInputRef.current ??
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
                        <div className={styles.codeField}>
                            <PlantCodeEntry
                                key={initial}
                                tenant={scope.tenant_id}
                                name="code"
                                initial={initial}
                                required
                                inputRef={codeInputRef}
                            />
                        </div>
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
        description?: string,
    ) {
        return (
            <button
                type="button"
                className={className}
                disabled={submitting}
                data-focus={focus}
                aria-describedby={description}
                onClick={onClick}
            >
                {label}
            </button>
        );
    }

    function renderBody({ connection, proposal, version }: PlantCodeOutput) {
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

        function content(controls: ReactNode, showingForm = false) {
            return (
                <>
                    {renderAlert(showingForm)}
                    {current}
                    {controls}
                </>
            );
        }

        if (proposal.state !== "none") {
            if (correcting)
                return content(
                    renderProposeForm(version, "correct", proposal.code),
                    true,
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
                case "checking": {
                    const agreedName =
                        proposal.agreed_registered_name?.trim() ?? "";
                    message = line(
                        agreedName
                            ? t(
                                  connected
                                      ? "checkingAgreedConnected"
                                      : "checkingAgreedEmpty",
                                  { code, name: agreedName },
                              )
                            : t(
                                  connected
                                      ? "checkingConnected"
                                      : "checkingEmpty",
                                  { code },
                              ),
                        true,
                    );
                    break;
                }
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
            return content(
                <>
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
                </>,
            );
        }

        if (!connected || effectiveMode.kind === "changing")
            return content(
                renderProposeForm(version, connected ? "change" : null),
                true,
            );

        if (effectiveMode.kind !== "confirmingRemove")
            return content(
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
                </div>,
            );
        return content(
            <div
                className={`notice ${styles.confirm}`}
                role="region"
                aria-labelledby={removeTitleId}
                aria-describedby={removeDescId}
            >
                <h3 id={removeTitleId} data-focus="confirm" tabIndex={-1}>
                    {t("removeConfirmTitle", { code: effectiveMode.code })}
                </h3>
                <div id={removeDescId}>
                    <DecisionTarget name={plantName} region={scope.region_id} />
                    <p>{t("removeConfirm")}</p>
                </div>
                <div className="button-group">
                    {actionButton(t("cancel"), () => cancelMode("remove"))}
                    {actionButton(
                        submitting ? common("working") : t("removeCode"),
                        () =>
                            void submitOperation({
                                operation: "remove",
                                code: effectiveMode.code,
                                expected_version: effectiveMode.version,
                            }),
                        undefined,
                        "button danger",
                        removeDescId,
                    )}
                </div>
            </div>,
        );
    }

    function renderAlert(showingForm: boolean) {
        if (write.status !== "error") return null;
        const text =
            write.connectRefused && conflictState(write.error)
                ? t("confirmationConflict")
                : writeErrorMessage(write.error);
        if (showingForm && write.fields.code === text) return null;
        return (
            <Notice key={write.attempt} error focus>
                <UnconfirmedTitle error={write.error} />
                {write.connectRefused && <strong>{t("connectRefused")}</strong>}
                <p className={styles.noticeText}>{text}</p>
            </Notice>
        );
    }

    if (onlyWhenUsed && !used && !resource.error) return null;
    return (
        <section
            ref={panelRef}
            id="plant-code"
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

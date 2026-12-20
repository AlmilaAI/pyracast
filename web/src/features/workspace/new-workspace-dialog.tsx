"use client";
import { useTranslations } from "next-intl";
import {
    useEffect,
    useId,
    useLayoutEffect,
    useRef,
    useState,
    type FormEvent,
} from "react";
import type { Tenant } from "@/lib/api";
import { api } from "@/lib/api/client";
import { ApiError, UnconfirmedError } from "@/lib/api/errors";
import { workspaceLabel } from "@/lib/identity";
import {
    submission,
    useSubmissionGuard,
    type Submission,
} from "@/lib/leave-guard";
import {
    Field,
    fieldEntries,
    FieldErrors,
    FormAlert,
    useErrorTitle,
    useWriteErrorMessage,
    type FieldEntry,
} from "@/ui/form";
import {
    findAppearedWorkspaces,
    mergeCreatedWorkspace,
    type PaginatedTenantList,
} from "./workspace-opening";
import styles from "./new-workspace-dialog.module.css";

type CreateState =
    | { status: "idle" }
    | {
          status: "submitting";
          knownIds: ReadonlySet<number>;
          active: Submission;
      }
    | {
          status: "failed";
          error: unknown;
          fields: Record<string, string>;
          entries: FieldEntry[];
      }
    | { status: "checking"; knownIds: ReadonlySet<number>; active: Submission }
    | {
          status: "unconfirmed";
          knownIds: ReadonlySet<number>;
          outcome: "found";
          appeared: Tenant[];
          allRows: Tenant[];
      }
    | {
          status: "unconfirmed";
          knownIds: ReadonlySet<number>;
          outcome: "not_found";
      }
    | {
          status: "unconfirmed";
          knownIds: ReadonlySet<number>;
          outcome: "check_failed";
      };

export function NewWorkspaceDialog({
    open,
    tenantsData,
    rows,
    reloadTenants,
    onClose,
    onCreated,
    onOpenWorkspace,
}: {
    open: boolean;
    tenantsData: PaginatedTenantList | undefined;
    rows: readonly Tenant[];
    reloadTenants: () => Promise<PaginatedTenantList>;
    onClose: () => void;
    onCreated: (created: Tenant, merged: PaginatedTenantList) => void;
    onOpenWorkspace: (tenantId: number) => void;
}) {
    if (!open) return null;
    return (
        <OpenNewWorkspaceDialog
            tenantsData={tenantsData}
            rows={rows}
            reloadTenants={reloadTenants}
            onClose={onClose}
            onCreated={onCreated}
            onOpenWorkspace={onOpenWorkspace}
        />
    );
}

function OpenNewWorkspaceDialog({
    tenantsData,
    rows,
    reloadTenants,
    onClose,
    onCreated,
    onOpenWorkspace,
}: {
    tenantsData: PaginatedTenantList | undefined;
    rows: readonly Tenant[];
    reloadTenants: () => Promise<PaginatedTenantList>;
    onClose: () => void;
    onCreated: (created: Tenant, merged: PaginatedTenantList) => void;
    onOpenWorkspace: (tenantId: number) => void;
}) {
    const t = useTranslations("Dashboard");
    const common = useTranslations("Common");
    const errors = useTranslations("Errors");
    const errorTitle = useErrorTitle();
    const writeErrorMessage = useWriteErrorMessage();
    const id = useId();
    const dialog = useRef<HTMLDialogElement>(null);
    const form = useRef<HTMLFormElement>(null);
    const input = useRef<HTMLInputElement>(null);
    const alert = useRef<HTMLDivElement>(null);
    const running = useRef(false);
    const [name, setName] = useState("");
    const [state, setState] = useState<CreateState>({ status: "idle" });

    const busy = state.status === "submitting" || state.status === "checking";
    const limitReached =
        state.status === "failed" &&
        state.error instanceof ApiError &&
        state.error.code === "unapproved_workspace_limit";
    useSubmissionGuard(busy ? state.active : null);

    useLayoutEffect(() => {
        dialog.current?.showModal();
        input.current?.focus();
    }, []);

    useLayoutEffect(() => {
        if (dialog.current && !dialog.current.open) dialog.current.showModal();
    });

    useEffect(() => {
        if (state.status === "failed" || state.status === "unconfirmed") {
            alert.current?.focus();
        }
    }, [state]);

    const closeWhenIdle = () => {
        if (!busy && !running.current) onClose();
    };

    async function checkWorkspaces(
        knownIds: ReadonlySet<number>,
        active: Submission,
    ) {
        setState({ status: "checking", knownIds, active });
        try {
            const refreshed = await reloadTenants();
            active.confirm();
            const appeared = findAppearedWorkspaces(
                knownIds,
                refreshed.results,
            );
            if (appeared.length > 0) {
                setState({
                    status: "unconfirmed",
                    knownIds,
                    outcome: "found",
                    appeared,
                    allRows: refreshed.results,
                });
            } else {
                setState({
                    status: "unconfirmed",
                    knownIds,
                    outcome: "not_found",
                });
            }
        } catch {
            active.confirm();
            setState({
                status: "unconfirmed",
                knownIds,
                outcome: "check_failed",
            });
        } finally {
            running.current = false;
        }
    }

    async function handleSubmit(event: FormEvent<HTMLFormElement>) {
        event.preventDefault();
        if (running.current || busy || limitReached) return;
        if (
            state.status === "unconfirmed" &&
            (state.outcome === "found" || state.outcome === "check_failed")
        ) {
            return;
        }
        running.current = true;
        const knownIds = new Set(rows.map((row) => row.id));
        const active = submission();
        setState({ status: "submitting", knownIds, active });
        try {
            const created = await api.post("/api/tenants/", {
                body: { name },
            });
            active.confirm();
            onCreated(created, mergeCreatedWorkspace(tenantsData, created));
        } catch (error) {
            if (error instanceof UnconfirmedError) {
                await checkWorkspaces(knownIds, active);
                return;
            }
            active.confirm();
            running.current = false;
            const fields = error instanceof ApiError ? error.fields : {};
            setState({
                status: "failed",
                error,
                fields,
                entries: fieldEntries(form.current, fields),
            });
        }
    }

    async function handleCheckAgain() {
        if (running.current || state.status !== "unconfirmed") return;
        running.current = true;
        const active = submission();
        await checkWorkspaces(state.knownIds, active);
    }

    const canSubmit =
        !limitReached &&
        (state.status === "idle" ||
            state.status === "failed" ||
            state.status === "submitting" ||
            (state.status === "unconfirmed" && state.outcome === "not_found"));

    const fields = state.status === "failed" ? state.fields : {};

    return (
        <dialog
            ref={dialog}
            className={styles.dialog}
            aria-labelledby={`${id}-title`}
            aria-describedby={`${id}-intro`}
            onCancel={(event) => {
                event.preventDefault();
                closeWhenIdle();
            }}
            onClose={closeWhenIdle}
        >
            <h2 id={`${id}-title`}>{t("newWorkspaceTitle")}</h2>
            <p id={`${id}-intro`} className={styles.intro}>
                {t("newWorkspaceIntro")}
            </p>
            <form ref={form} onSubmit={(event) => void handleSubmit(event)}>
                <FieldErrors value={fields}>
                    <Field
                        label={t("newWorkspaceName")}
                        name="name"
                        value={name}
                        onChange={(event) => setName(event.target.value)}
                        maxLength={200}
                        required
                        autoComplete="organization"
                        disabled={busy || limitReached}
                        ref={input}
                    />
                </FieldErrors>

                {state.status === "checking" && (
                    <p className={styles.status} role="status">
                        {t("checkingWorkspaces")}
                    </p>
                )}

                {state.status === "failed" && (
                    <FormAlert
                        alertRef={alert}
                        title={errorTitle(state.error, common("saveFailed"))}
                        message={writeErrorMessage(state.error)}
                        entries={state.entries}
                        onSelect={() => input.current?.focus()}
                    />
                )}

                {state.status === "unconfirmed" &&
                    state.outcome === "found" && (
                        <>
                            <div
                                className="notice"
                                role="status"
                                tabIndex={-1}
                                ref={alert}
                            >
                                <strong>
                                    {t("newWorkspaceUnconfirmedFoundTitle")}
                                </strong>
                                <p>{t("newWorkspaceUnconfirmedFound")}</p>
                            </div>
                            <ul className={styles.appeared}>
                                {state.appeared.map((row) => (
                                    <li key={row.id}>
                                        <span className={styles.appearedName}>
                                            {workspaceLabel(
                                                state.allRows,
                                                row,
                                                t("workspace"),
                                            )}
                                        </span>
                                        <button
                                            type="button"
                                            className="button"
                                            onClick={() =>
                                                onOpenWorkspace(row.id)
                                            }
                                        >
                                            {t("openWorkspace")}
                                        </button>
                                    </li>
                                ))}
                            </ul>
                        </>
                    )}

                {state.status === "unconfirmed" &&
                    state.outcome === "not_found" && (
                        <FormAlert
                            alertRef={alert}
                            title={errors("unconfirmedTitle")}
                            message={t("newWorkspaceUnconfirmedMissing")}
                        />
                    )}

                {state.status === "unconfirmed" &&
                    state.outcome === "check_failed" && (
                        <FormAlert
                            alertRef={alert}
                            title={errors("unconfirmedTitle")}
                            message={t("newWorkspaceUnconfirmedRetryCheck")}
                        />
                    )}

                <div className={styles.actions}>
                    {canSubmit && (
                        <button
                            type="submit"
                            className="button"
                            disabled={busy}
                        >
                            {state.status === "submitting"
                                ? common("saving")
                                : t("createWorkspace")}
                        </button>
                    )}

                    {state.status === "unconfirmed" &&
                        (state.outcome === "not_found" ||
                            state.outcome === "check_failed") && (
                            <button
                                type="button"
                                className={
                                    state.outcome === "check_failed"
                                        ? "button"
                                        : "button secondary"
                                }
                                onClick={() => void handleCheckAgain()}
                            >
                                {t("checkWorkspacesAgain")}
                            </button>
                        )}

                    <button
                        type="button"
                        className="button secondary"
                        disabled={busy}
                        onClick={closeWhenIdle}
                    >
                        {state.status === "unconfirmed" || limitReached
                            ? t("close")
                            : t("cancel")}
                    </button>
                </div>
            </form>
        </dialog>
    );
}

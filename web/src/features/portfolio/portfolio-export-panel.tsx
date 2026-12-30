"use client";
import { useQueryClient } from "@tanstack/react-query";
import { useLocale, useTranslations } from "next-intl";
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
import { StepUpPrompt, useStepUp } from "@/features/account/step-up";
import { apiUrl, buildUrl } from "@/lib/api/client";
import { answerLost, ApiError, displayMessage } from "@/lib/api/errors";
import { keys } from "@/lib/api/keys";
import { useApiQuery, useOwner, type Stored } from "@/lib/api/query";
import { useFormat } from "@/lib/format/use-format";
import {
    submission,
    useSubmissionGuard,
    type Submission,
} from "@/lib/leave-guard";
import type { components } from "@/lib/schema";
import { useSessionClock } from "@/lib/session-client";
import { useDateEcho } from "@/ui/date-echo";
import { SkeletonRows } from "@/ui/skeleton";
import { Notice, ReadFailed, RefreshFailed, Tag, type Tone } from "@/ui/ui";
import {
    copyToClipboard,
    downloadPortfolioFile,
    FEED_BASIC_USERNAME,
    feedTokenWrite,
    feedUrl,
    hasDuplicateActiveName,
    isValidPortfolioDate,
    MAX_ACTIVE_TOKENS,
    MAX_TOKEN_NAME_LENGTH,
    normalizeTokenName,
    portfolioDateBounds,
    retryAfterSeconds,
    stripSecret,
    tokenStatus,
    type ConfirmDialogState,
    type FeedToken,
    type FeedTokenSecret,
    type PortfolioFormat,
    type SecretDialogState,
    type TokenStatus,
} from "./portfolio-export-model";

type FeedTokensPayload = components["schemas"]["FeedTokensOutput"];

let lastCopyAnnouncement = "";

function CopyControl({
    value,
    label,
    copiedLabel,
    failedLabel,
    testId,
}: {
    value: string;
    label: string;
    copiedLabel: string;
    failedLabel: string;
    testId: string;
}) {
    const [outcome, setOutcome] = useState<{
        status: "idle" | "copied" | "failed";
        message: string;
    }>({ status: "idle", message: "" });
    const timerRef = useRef<number | undefined>(undefined);

    useEffect(
        () => () => {
            window.clearTimeout(timerRef.current);
        },
        [],
    );

    async function handleCopy() {
        window.clearTimeout(timerRef.current);
        const ok = await copyToClipboard(value);
        let message = ok ? copiedLabel : failedLabel;
        if (message === lastCopyAnnouncement) message += "\u00A0";
        lastCopyAnnouncement = message;
        setOutcome({ status: ok ? "copied" : "failed", message });
        timerRef.current = window.setTimeout(() => {
            setOutcome({ status: "idle", message: "" });
        }, 2500);
    }

    return (
        <span className="pe-copy-wrap">
            <button
                type="button"
                className="button secondary pe-copy-btn"
                data-copy-control={testId}
                onClick={() => void handleCopy()}
            >
                {label}
            </button>
            <span
                className="pe-copy-status"
                role="status"
                data-copy-status={testId}
                data-failed={outcome.status === "failed" ? "true" : undefined}
            >
                {outcome.message}
            </span>
        </span>
    );
}

function SecretDialog({
    state,
    csvUrl,
    xlsxUrl,
    onClose,
}: {
    state: SecretDialogState;
    csvUrl: string;
    xlsxUrl: string;
    onClose: () => void;
}) {
    const t = useTranslations("PortfolioExports");
    const format = useFormat();
    const id = useId();
    const dialogRef = useRef<HTMLDialogElement>(null);
    const titleRef = useRef<HTMLHeadingElement>(null);

    useLayoutEffect(() => {
        const dialog = dialogRef.current;
        if (dialog && !dialog.open) dialog.showModal();
        titleRef.current?.focus();
    }, []);

    const closeDialog = () => {
        dialogRef.current?.close();
        onClose();
    };

    return (
        <dialog
            ref={dialogRef}
            className="pe-dialog"
            aria-labelledby={`${id}-title`}
            data-feed-secret-dialog=""
            onCancel={(event) => {
                event.preventDefault();
                closeDialog();
            }}
            onClose={onClose}
        >
            <div className="pe-dialog-body">
                <h2 ref={titleRef} tabIndex={-1} id={`${id}-title`}>
                    {state.mode === "minted"
                        ? t("secretMintedTitle", { name: state.name })
                        : t("secretRotatedTitle", { name: state.name })}
                </h2>
                <Notice warning>{t("oneTimeWarning")}</Notice>
                <p className="pe-meta">
                    <span>
                        {t("expiresAt", {
                            time: format.deviceTime(state.expiresAt),
                        })}
                    </span>
                </p>

                <div className="pe-url-box">
                    <span className="pe-url-label">{t("secretLabel")}</span>
                    <div className="pe-copy-row">
                        <code className="pe-code" data-feed-secret-value="">
                            {state.secret}
                        </code>
                        <CopyControl
                            value={state.secret}
                            label={t("copyToken")}
                            copiedLabel={t("copied")}
                            failedLabel={t("copyFailed")}
                            testId="secret"
                        />
                    </div>
                </div>

                <div className="pe-url-box">
                    <span className="pe-url-label">{t("feedUrlLabel")}</span>
                    <div className="pe-copy-row">
                        <code className="pe-code" data-feed-dialog-url="">
                            {csvUrl}
                        </code>
                        <CopyControl
                            value={csvUrl}
                            label={t("copyUrl")}
                            copiedLabel={t("copied")}
                            failedLabel={t("copyFailed")}
                            testId="dialog-url"
                        />
                    </div>
                </div>

                <div className="pe-url-box">
                    <span className="pe-url-label">{t("usernameLabel")}</span>
                    <div className="pe-copy-row">
                        <code className="pe-code" data-feed-dialog-username="">
                            {FEED_BASIC_USERNAME}
                        </code>
                        <CopyControl
                            value={FEED_BASIC_USERNAME}
                            label={t("copyUsername")}
                            copiedLabel={t("copied")}
                            failedLabel={t("copyFailed")}
                            testId="username"
                        />
                    </div>
                </div>

                <h3>{t("setupHeading")}</h3>
                <ol className="pe-steps">
                    <li>{t("setupStep1")}</li>
                    <li>{t("setupStep2")}</li>
                    <li>{t("setupStep3", { xlsxUrl })}</li>
                </ol>

                <div className="pe-dialog-actions">
                    <button
                        type="button"
                        className="button"
                        onClick={closeDialog}
                    >
                        {t("close")}
                    </button>
                </div>
            </div>
        </dialog>
    );
}

function ConfirmTokenDialog({
    state,
    pending,
    onCancel,
    onConfirm,
}: {
    state: ConfirmDialogState;
    pending: boolean;
    onCancel: () => void;
    onConfirm: () => void;
}) {
    const t = useTranslations("PortfolioExports");
    const id = useId();
    const dialogRef = useRef<HTMLDialogElement>(null);
    const cancelRef = useRef<HTMLButtonElement>(null);

    useLayoutEffect(() => {
        const dialog = dialogRef.current;
        if (dialog && !dialog.open) dialog.showModal();
        cancelRef.current?.focus();
    }, []);

    const closeWhenIdle = () => {
        if (!pending) {
            const dialog = dialogRef.current;
            if (dialog?.open) dialog.close();
            else onCancel();
        }
    };

    const isRevoke = state.kind === "revoke";

    return (
        <dialog
            ref={dialogRef}
            className="pe-dialog"
            aria-labelledby={`${id}-title`}
            aria-describedby={`${id}-body`}
            data-feed-confirm-dialog={state.kind}
            onCancel={(event) => {
                event.preventDefault();
                closeWhenIdle();
            }}
            onClose={() => {
                if (!pending) onCancel();
            }}
        >
            <div className="pe-dialog-body">
                <h2 id={`${id}-title`}>
                    {isRevoke
                        ? t("confirmRevokeTitle", { name: state.token.name })
                        : t("confirmRotateTitle", { name: state.token.name })}
                </h2>
                <p id={`${id}-body`}>
                    {isRevoke ? t("confirmRevokeBody") : t("confirmRotateBody")}
                </p>
                <div className="pe-dialog-actions">
                    <button
                        ref={cancelRef}
                        type="button"
                        className="button secondary"
                        disabled={pending}
                        onClick={closeWhenIdle}
                    >
                        {t("cancel")}
                    </button>
                    <button
                        type="button"
                        className={isRevoke ? "button danger" : "button"}
                        disabled={pending}
                        aria-busy={pending}
                        onClick={onConfirm}
                    >
                        {pending
                            ? isRevoke
                                ? t("revoking")
                                : t("rotating")
                            : isRevoke
                              ? t("revoke")
                              : t("rotate")}
                    </button>
                </div>
            </div>
        </dialog>
    );
}

const STATUS_TONE: Record<TokenStatus, Tone> = {
    active: "success",
    expired: "warning",
    revoked: "neutral",
};

function TokenRow({
    token,
    status,
    busy,
    onRequestAction,
}: {
    token: FeedToken;
    status: TokenStatus;
    busy: boolean;
    onRequestAction: (
        kind: "rotate" | "revoke",
        token: FeedToken,
        opener: HTMLElement,
    ) => void;
}) {
    const t = useTranslations("PortfolioExports");
    const format = useFormat();
    const statusLabel =
        status === "active"
            ? t("statusActive")
            : status === "expired"
              ? t("statusExpired")
              : t("statusRevoked");

    return (
        <li
            className="pe-token-item"
            data-feed-token={token.id}
            data-token-status={status}
        >
            <div className="pe-token-info">
                <div className="pe-token-title">
                    <strong>{token.name}</strong>
                    <Tag tone={STATUS_TONE[status]}>{statusLabel}</Tag>
                    {token.generation > 1 && (
                        <span className="pe-count">
                            {t("generation", { count: token.generation })}
                        </span>
                    )}
                </div>
                <p className="pe-meta">
                    <span>
                        {t("createdAt", {
                            time: format.deviceTime(token.created_at),
                        })}
                    </span>
                    <span>
                        {token.last_used_at
                            ? t("lastUsedAt", {
                                  time: format.deviceTime(token.last_used_at),
                              })
                            : t("neverUsed")}
                    </span>
                    <span>
                        {token.revoked_at
                            ? t("revokedAt", {
                                  time: format.deviceTime(token.revoked_at),
                              })
                            : t("expiresAt", {
                                  time: format.deviceTime(token.expires_at),
                              })}
                    </span>
                </p>
            </div>
            {status !== "revoked" && (
                <div className="pe-token-actions">
                    <button
                        type="button"
                        className="button secondary"
                        aria-label={t("rotateAria", { name: token.name })}
                        disabled={busy}
                        onClick={(event) =>
                            onRequestAction(
                                "rotate",
                                token,
                                event.currentTarget,
                            )
                        }
                    >
                        {t("rotate")}
                    </button>
                    <button
                        type="button"
                        className="button secondary"
                        aria-label={t("revokeAria", { name: token.name })}
                        disabled={busy}
                        onClick={(event) =>
                            onRequestAction(
                                "revoke",
                                token,
                                event.currentTarget,
                            )
                        }
                    >
                        {t("revoke")}
                    </button>
                </div>
            )}
        </li>
    );
}

function PortfolioDownloadsSection({
    tenantId,
    approvedPlantCount,
    sitesLoaded,
}: {
    tenantId: number;
    approvedPlantCount: number;
    sitesLoaded: boolean;
}) {
    const t = useTranslations("PortfolioExports");
    const locale = useLocale();
    const nowMs = useSessionClock();
    const dateInputId = useId();
    const dateErrorId = useId();
    const bounds = useMemo(() => portfolioDateBounds(new Date(nowMs)), [nowMs]);
    const [deliveryDate, setDeliveryDate] = useState(
        () => portfolioDateBounds().tomorrow,
    );
    const [dateError, setDateError] = useState<string | null>(null);
    const [downloading, setDownloading] = useState<PortfolioFormat | null>(
        null,
    );
    const [downloadError, setDownloadError] = useState<string | null>(null);
    const [downloadStarted, setDownloadStarted] = useState(false);
    const dateRef = useRef<HTMLInputElement>(null);
    const activeDownload = useRef(false);

    const isEmpty = sitesLoaded && approvedPlantCount === 0;
    const busy = downloading !== null;

    async function handleDownload(format: PortfolioFormat) {
        if (activeDownload.current || isEmpty) return;
        const currentBounds = portfolioDateBounds(new Date());
        if (!isValidPortfolioDate(deliveryDate, currentBounds)) {
            setDateError(
                t("invalidDate", {
                    min: currentBounds.min,
                    max: currentBounds.max,
                }),
            );
            setDownloadError(null);
            dateRef.current?.focus();
            return;
        }
        activeDownload.current = true;
        setDateError(null);
        setDownloadError(null);
        setDownloadStarted(false);
        setDownloading(format);
        try {
            await downloadPortfolioFile(tenantId, deliveryDate, format, locale);
            setDownloadStarted(true);
        } catch (error) {
            const retry = retryAfterSeconds(error);
            setDownloadError(
                retry !== null
                    ? t("rateLimited", { seconds: retry })
                    : displayMessage(error, t("downloadFailed")),
            );
        } finally {
            activeDownload.current = false;
            setDownloading(null);
        }
    }

    const dateEcho = useDateEcho(deliveryDate);
    const dateEchoId = `${dateInputId}-date`;
    const dateDescribedBy =
        [dateError ? dateErrorId : "", dateEcho ? dateEchoId : ""]
            .filter(Boolean)
            .join(" ") || undefined;

    return (
        <div className="pe-section" data-portfolio-downloads="">
            <div className="pe-head">
                <h2>{t("exportHeading")}</h2>
                {sitesLoaded && approvedPlantCount > 0 && (
                    <span className="pe-count">
                        {t("approvedCount", { count: approvedPlantCount })}
                    </span>
                )}
            </div>
            {isEmpty && (
                <p className="fine" data-portfolio-empty="">
                    {t("emptyPortfolio")}
                </p>
            )}
            <div className="pe-controls">
                <div className="field">
                    <label htmlFor={dateInputId}>{t("dateLabel")}</label>
                    <input
                        ref={dateRef}
                        id={dateInputId}
                        type="date"
                        className="pe-date-input"
                        min={bounds.min}
                        max={bounds.max}
                        value={deliveryDate}
                        disabled={busy || isEmpty}
                        aria-invalid={dateError ? true : undefined}
                        aria-describedby={dateDescribedBy}
                        onChange={(event) => {
                            setDeliveryDate(event.target.value);
                            setDateError(null);
                            setDownloadError(null);
                            setDownloadStarted(false);
                        }}
                    />
                    {dateEcho && (
                        <span
                            className="field-hint field-date-echo"
                            id={dateEchoId}
                        >
                            {dateEcho}
                        </span>
                    )}
                    {dateError && (
                        <span className="field-error" id={dateErrorId}>
                            {dateError}
                        </span>
                    )}
                </div>
                <div className="pe-actions">
                    <button
                        type="button"
                        className="button"
                        data-portfolio-download="xlsx"
                        disabled={busy || isEmpty}
                        aria-busy={downloading === "xlsx" || undefined}
                        onClick={() => void handleDownload("xlsx")}
                    >
                        {downloading === "xlsx"
                            ? t("preparing")
                            : t("downloadXlsx")}
                    </button>
                    <button
                        type="button"
                        className="button secondary"
                        data-portfolio-download="csv"
                        disabled={busy || isEmpty}
                        aria-busy={downloading === "csv" || undefined}
                        onClick={() => void handleDownload("csv")}
                    >
                        {downloading === "csv"
                            ? t("preparing")
                            : t("downloadCsv")}
                    </button>
                </div>
            </div>
            {downloadError && (
                <div data-portfolio-download-error="">
                    <Notice error>{downloadError}</Notice>
                </div>
            )}
            <p className="sr-only" role="status">
                {downloadStarted ? t("downloadStarted") : ""}
            </p>
        </div>
    );
}

const REFRESH_ERROR_CODES = new Set([
    "not_found",
    "feed_token_changed",
    "feed_token_revoked",
    "feed_token_limit_reached",
]);

function FeedTokensSection({
    tenantId,
    userEmail,
    onBusyChange,
}: {
    tenantId: number;
    userEmail: string;
    onBusyChange: (busy: boolean) => void;
}) {
    const t = useTranslations("PortfolioExports");
    const stepUp = useStepUp();
    const client = useQueryClient();
    const owner = useOwner();
    const nowMs = useSessionClock();
    const nameInputId = useId();
    const nameErrorId = useId();
    const headingRef = useRef<HTMLHeadingElement>(null);
    const nameInputRef = useRef<HTMLInputElement>(null);
    const openerRef = useRef<HTMLElement | null>(null);
    const mountedRef = useRef(true);
    const mutatingRef = useRef(false);

    const [tokenName, setTokenName] = useState("");
    const [nameError, setNameError] = useState<string | null>(null);
    const [mutating, setMutating] = useState<
        "create" | "rotate" | "revoke" | null
    >(null);
    const [activeSubmission, setActiveSubmission] = useState<Submission | null>(
        null,
    );
    const [unconfirmedBlocked, setUnconfirmedBlocked] = useState(false);
    const [actionError, setActionError] = useState<string | null>(null);
    const [revokedNotice, setRevokedNotice] = useState<string | null>(null);
    const [confirmDialog, setConfirmDialog] =
        useState<ConfirmDialogState | null>(null);
    const [secretDialog, setSecretDialog] = useState<SecretDialogState | null>(
        null,
    );
    const [focusRestoreTick, setFocusRestoreTick] = useState(0);

    const tokenQueryKey = useMemo(
        () =>
            keys.request(owner, "/api/tenants/{tenant_id}/feed-tokens/", {
                path: { tenant_id: tenantId },
            }),
        [owner, tenantId],
    );
    const tokensQuery = useApiQuery("/api/tenants/{tenant_id}/feed-tokens/", {
        path: { tenant_id: tenantId },
    });

    const tokens = useMemo(
        () => tokensQuery.data?.tokens ?? [],
        [tokensQuery.data?.tokens],
    );
    const activeCount = useMemo(
        () =>
            tokens.filter((item) => tokenStatus(item, nowMs) === "active")
                .length,
        [tokens, nowMs],
    );
    const origin = typeof window !== "undefined" ? window.location.origin : "";
    const csvFeedUrl = feedUrl(origin, tenantId, "csv");
    const xlsxFeedUrl = feedUrl(origin, tenantId, "xlsx");
    const limitReached = activeCount >= MAX_ACTIVE_TOKENS;
    const busy =
        mutating !== null || Boolean(stepUp.pending) || unconfirmedBlocked;

    useSubmissionGuard(activeSubmission);

    useEffect(() => {
        onBusyChange(mutating !== null);
        return () => onBusyChange(false);
    }, [mutating, onBusyChange]);

    const clearSecret = useCallback(() => {
        setSecretDialog(null);
    }, []);

    useEffect(() => {
        mountedRef.current = true;
        window.addEventListener("pagehide", clearSecret);
        return () => {
            mountedRef.current = false;
            window.removeEventListener("pagehide", clearSecret);
            setSecretDialog(null);
        };
    }, [clearSecret]);

    useLayoutEffect(() => {
        if (focusRestoreTick === 0 || confirmDialog || secretDialog) return;
        const opener = openerRef.current;
        openerRef.current = null;
        if (opener?.isConnected && !opener.hasAttribute("disabled")) {
            opener.focus();
        } else {
            headingRef.current?.focus();
        }
    }, [confirmDialog, focusRestoreTick, secretDialog]);

    const tokensRef = useRef(tokens);
    useEffect(() => {
        tokensRef.current = tokens;
    }, [tokens]);

    async function updateTokenCache(
        updater: (current: readonly FeedToken[]) => FeedToken[],
    ) {
        await client.cancelQueries({ queryKey: tokenQueryKey, exact: true });
        const stored =
            client.getQueryData<Stored<FeedTokensPayload>>(tokenQueryKey);
        const current =
            stored && "value" in stored
                ? stored.value.tokens
                : tokensRef.current;
        tokensQuery.replace({ tokens: updater(current) });
    }

    async function refreshTokenList(): Promise<boolean> {
        await client.cancelQueries({ queryKey: tokenQueryKey, exact: true });
        try {
            await tokensQuery.reload();
            return true;
        } catch {
            return false;
        }
    }

    async function handleTokenMutationError(error: unknown) {
        if (answerLost(error)) {
            setUnconfirmedBlocked(true);
            const refreshed = await refreshTokenList();
            if (!mountedRef.current) return;
            if (refreshed) {
                setUnconfirmedBlocked(false);
                setActionError(t("unconfirmedWrite"));
            } else {
                setActionError(t("unconfirmedCheckFailed"));
            }
            return;
        }
        const retry = retryAfterSeconds(error);
        if (retry !== null) {
            setActionError(t("rateLimited", { seconds: retry }));
            return;
        }
        if (error instanceof ApiError) {
            if (error.fields.name) {
                setNameError(error.fields.name);
                openerRef.current = nameInputRef.current;
                setFocusRestoreTick((tick) => tick + 1);
                return;
            }
            const needsRefresh =
                error.status === 404 ||
                (error.code !== null && REFRESH_ERROR_CODES.has(error.code));
            if (needsRefresh) {
                await refreshTokenList();
                if (!mountedRef.current) return;
                if (error.status === 404 || error.code === "not_found") {
                    setActionError(t("tokenNotFound"));
                    return;
                }
                if (error.code === "feed_token_changed") {
                    setActionError(t("tokenChanged"));
                    return;
                }
            }
        }
        setActionError(displayMessage(error, t("tokenActionFailed")));
    }

    async function executeWrite<T>({
        kind,
        request,
        resume,
        onSuccess,
    }: {
        kind: "create" | "rotate" | "revoke";
        request: { method: "POST" | "DELETE"; url: string; body?: unknown };
        resume: () => Promise<void>;
        onSuccess: (data: T) => Promise<void>;
    }) {
        if (mutatingRef.current) return;
        const active = submission();
        mutatingRef.current = true;
        setActiveSubmission(active);
        setMutating(kind);
        setActionError(null);
        setRevokedNotice(null);
        try {
            const outcome = await feedTokenWrite<T>(request);
            active.confirm();
            if (!mountedRef.current) return;
            if (outcome.kind === "step_up") {
                setConfirmDialog(null);
                mutatingRef.current = false;
                setActiveSubmission(null);
                setMutating(null);
                await stepUp.confirmed(outcome.result, resume);
                return;
            }
            await onSuccess(outcome.data);
        } catch (error) {
            active.confirm();
            if (mountedRef.current) {
                setConfirmDialog(null);
                await handleTokenMutationError(error);
            }
        } finally {
            if (mountedRef.current) {
                mutatingRef.current = false;
                setActiveSubmission(null);
                setMutating(null);
            }
        }
    }

    async function runMint(cleanedName: string) {
        await executeWrite<FeedTokenSecret>({
            kind: "create",
            request: {
                method: "POST",
                url: apiUrl("/api/tenants/{tenant_id}/feed-tokens/", {
                    path: { tenant_id: tenantId },
                }),
                body: { name: cleanedName },
            },
            resume: () => runMint(cleanedName),
            onSuccess: async (created) => {
                const cleanRow = stripSecret(created);
                await updateTokenCache((current) => [
                    cleanRow,
                    ...current.filter((item) => item.id !== cleanRow.id),
                ]);
                if (!mountedRef.current) return;
                setTokenName("");
                setSecretDialog({
                    mode: "minted",
                    name: created.name,
                    expiresAt: created.expires_at,
                    secret: created.token,
                });
            },
        });
    }

    async function runRotate(token: FeedToken) {
        await executeWrite<FeedTokenSecret>({
            kind: "rotate",
            request: {
                method: "POST",
                url: buildUrl(
                    "/api/tenants/{tenant_id}/feed-tokens/{token_id}/rotate/",
                    { path: { tenant_id: tenantId, token_id: token.id } },
                ),
                body: { expected_generation: token.generation },
            },
            resume: () => runRotate(token),
            onSuccess: async (rotated) => {
                const cleanRow = stripSecret(rotated);
                await updateTokenCache((current) =>
                    current.map((item) =>
                        item.id === cleanRow.id ? cleanRow : item,
                    ),
                );
                if (!mountedRef.current) return;
                setConfirmDialog(null);
                setSecretDialog({
                    mode: "rotated",
                    name: rotated.name,
                    expiresAt: rotated.expires_at,
                    secret: rotated.token,
                });
            },
        });
    }

    async function runRevoke(token: FeedToken) {
        await executeWrite<null>({
            kind: "revoke",
            request: {
                method: "DELETE",
                url: buildUrl(
                    "/api/tenants/{tenant_id}/feed-tokens/{token_id}/",
                    { path: { tenant_id: tenantId, token_id: token.id } },
                ),
            },
            resume: () => runRevoke(token),
            onSuccess: async () => {
                const nowIso = new Date().toISOString();
                await updateTokenCache((current) =>
                    current.map((item) =>
                        item.id === token.id
                            ? { ...item, revoked_at: item.revoked_at ?? nowIso }
                            : item,
                    ),
                );
                if (!mountedRef.current) return;
                setConfirmDialog(null);
                setRevokedNotice(t("revokedNotice", { name: token.name }));
                setFocusRestoreTick((tick) => tick + 1);
                void refreshTokenList();
            },
        });
    }

    function handleMintSubmit(event: FormEvent<HTMLFormElement>) {
        event.preventDefault();
        if (busy || limitReached) return;
        const cleaned = normalizeTokenName(tokenName);
        if (!cleaned) {
            setNameError(t("blankName"));
            nameInputRef.current?.focus();
            return;
        }
        if (hasDuplicateActiveName(tokens, cleaned, nowMs)) {
            setNameError(t("duplicateName"));
            nameInputRef.current?.focus();
            return;
        }
        setNameError(null);
        openerRef.current = nameInputRef.current;
        void runMint(cleaned);
    }

    return (
        <div className="pe-section" data-feed-tokens="">
            <div className="pe-head">
                <h2 ref={headingRef} tabIndex={-1}>
                    {t("tokensHeading")}
                </h2>
                {tokensQuery.data && (
                    <span className="pe-count" data-feed-active-count="">
                        {t("activeSlots", {
                            active: activeCount,
                            limit: MAX_ACTIVE_TOKENS,
                        })}
                    </span>
                )}
            </div>

            <div className="pe-url-box">
                <span className="pe-url-label">{t("feedUrlLabel")}</span>
                <div className="pe-copy-row">
                    <code className="pe-code" data-feed-csv-url="">
                        {csvFeedUrl}
                    </code>
                    <CopyControl
                        value={csvFeedUrl}
                        label={t("copyUrl")}
                        copiedLabel={t("copied")}
                        failedLabel={t("copyFailed")}
                        testId="panel-url"
                    />
                </div>
                <p className="fine">{t("feedUrlHint")}</p>
            </div>

            {tokensQuery.loading ? (
                <SkeletonRows
                    variant="outage-row"
                    count={2}
                    label={t("loadingTokens")}
                />
            ) : tokensQuery.error && !tokensQuery.data ? (
                <ReadFailed resource={tokensQuery} />
            ) : (
                <>
                    <RefreshFailed
                        resource={
                            unconfirmedBlocked
                                ? {
                                      ...tokensQuery,
                                      retry: () => {
                                          void (async () => {
                                              const ok =
                                                  await refreshTokenList();
                                              if (mountedRef.current && ok) {
                                                  setUnconfirmedBlocked(false);
                                                  setActionError(
                                                      t("unconfirmedWrite"),
                                                  );
                                              }
                                          })();
                                      },
                                  }
                                : tokensQuery
                        }
                    />
                    <form
                        className="pe-token-form"
                        onSubmit={handleMintSubmit}
                        noValidate
                    >
                        <div className="field">
                            <label htmlFor={nameInputId}>
                                {t("tokenNameLabel")}
                            </label>
                            <input
                                ref={nameInputRef}
                                id={nameInputId}
                                name="token_name"
                                type="text"
                                maxLength={MAX_TOKEN_NAME_LENGTH}
                                placeholder={t("tokenNamePlaceholder")}
                                value={tokenName}
                                disabled={busy || limitReached}
                                aria-invalid={nameError ? true : undefined}
                                aria-describedby={
                                    nameError ? nameErrorId : undefined
                                }
                                onChange={(event) => {
                                    setTokenName(event.target.value);
                                    setNameError(null);
                                }}
                            />
                            {nameError && (
                                <span
                                    className="field-error"
                                    id={nameErrorId}
                                    data-token-name-error=""
                                >
                                    {nameError}
                                </span>
                            )}
                        </div>
                        <div className="pe-actions">
                            <button
                                type="submit"
                                className="button"
                                data-feed-create-btn=""
                                disabled={busy || limitReached}
                                aria-busy={mutating === "create" || undefined}
                            >
                                {mutating === "create"
                                    ? t("creating")
                                    : t("createToken")}
                            </button>
                        </div>
                    </form>

                    {limitReached && (
                        <p className="fine" data-feed-limit-notice="">
                            {t("limitReached", { limit: MAX_ACTIVE_TOKENS })}
                        </p>
                    )}

                    {stepUp.pending && (
                        <div data-feed-step-up="">
                            <StepUpPrompt
                                stepUp={stepUp}
                                email={userEmail}
                                onError={setActionError}
                            />
                        </div>
                    )}

                    {actionError && (
                        <div data-feed-action-error="">
                            <Notice error focus>
                                {actionError}
                            </Notice>
                        </div>
                    )}

                    {revokedNotice && (
                        <div data-feed-revoked-notice="">
                            <Notice>{revokedNotice}</Notice>
                        </div>
                    )}

                    {tokens.length === 0 ? (
                        <p className="fine" data-feed-empty="">
                            {t("noTokens")}
                        </p>
                    ) : (
                        <ul className="pe-token-list">
                            {tokens.map((token) => (
                                <TokenRow
                                    key={token.id}
                                    token={token}
                                    status={tokenStatus(token, nowMs)}
                                    busy={busy}
                                    onRequestAction={(kind, target, opener) => {
                                        openerRef.current = opener;
                                        setActionError(null);
                                        setRevokedNotice(null);
                                        setConfirmDialog({
                                            kind,
                                            token: target,
                                        });
                                    }}
                                />
                            ))}
                        </ul>
                    )}
                </>
            )}

            {confirmDialog && (
                <ConfirmTokenDialog
                    state={confirmDialog}
                    pending={mutating === "rotate" || mutating === "revoke"}
                    onCancel={() => {
                        setConfirmDialog(null);
                        setFocusRestoreTick((tick) => tick + 1);
                    }}
                    onConfirm={() => {
                        if (confirmDialog.kind === "rotate") {
                            void runRotate(confirmDialog.token);
                        } else {
                            void runRevoke(confirmDialog.token);
                        }
                    }}
                />
            )}

            {secretDialog && (
                <SecretDialog
                    state={secretDialog}
                    csvUrl={csvFeedUrl}
                    xlsxUrl={xlsxFeedUrl}
                    onClose={() => {
                        clearSecret();
                        setFocusRestoreTick((tick) => tick + 1);
                    }}
                />
            )}
        </div>
    );
}

export function PortfolioExportPanel({
    tenantId,
    approvedPlantCount,
    sitesLoaded,
    tokenAccess,
    userEmail,
    onBusyChange,
}: {
    tenantId: number;
    approvedPlantCount: number;
    sitesLoaded: boolean;
    tokenAccess: "manage" | "admin_only" | "unavailable";
    userEmail: string;
    onBusyChange: (busy: boolean) => void;
}) {
    const t = useTranslations("PortfolioExports");

    return (
        <div className="pe-stack" data-portfolio-export-panel="">
            <PortfolioDownloadsSection
                tenantId={tenantId}
                approvedPlantCount={approvedPlantCount}
                sitesLoaded={sitesLoaded}
            />
            {tokenAccess === "manage" ? (
                <FeedTokensSection
                    tenantId={tenantId}
                    userEmail={userEmail}
                    onBusyChange={onBusyChange}
                />
            ) : (
                <div className="pe-section" data-feed-tokens-restricted="">
                    <div className="pe-head">
                        <h2>{t("tokensHeading")}</h2>
                    </div>
                    <p className="fine">
                        {tokenAccess === "unavailable"
                            ? t("supportUnavailable")
                            : t("adminOnly")}
                    </p>
                </div>
            )}
        </div>
    );
}

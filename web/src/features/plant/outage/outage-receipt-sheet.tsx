"use client";
import { useTranslations } from "next-intl";
import {
    useEffect,
    useEffectEvent,
    useId,
    useLayoutEffect,
    useRef,
    useState,
    type RefObject,
} from "react";
import { useWorkspaceMembership } from "@/features/workspace/workspace-shell";
import type { PlantScope } from "@/lib/api";
import { api, type Answer } from "@/lib/api/client";
import { answerLost, ApiError, displayMessage } from "@/lib/api/errors";
import { useApiQuery } from "@/lib/api/query";
import { MISSING } from "@/lib/format/number";
import { useFormat } from "@/lib/format/use-format";
import { exportStem } from "@/lib/identity";
import { useExportPlant } from "@/ui/export-plant";
import { usePlantUnits } from "@/ui/plant-units";
import { SkeletonRows } from "@/ui/skeleton";
import {
    buildWhatsappSummary,
    dbpDeadlineOf,
    type AckActionState,
    type AcknowledgementRecord,
    type AcknowledgementStatus,
    type CopyFeedback,
    type DbpDeadline,
    type OutageCardRow,
} from "./outage-receipt-model";

const HISTORY_PATH =
    "/api/tenants/{tenant_id}/regions/{region_id}/plants/{plant_id}/outages/{incident_id}/acknowledgements/";
const ACKNOWLEDGE_PATH =
    "/api/tenants/{tenant_id}/regions/{region_id}/plants/{plant_id}/outages/{incident_id}/acknowledge/";

type HistoryPage = Answer<typeof HISTORY_PATH, "get">;

type UncertainEntry = {
    pending: Promise<HistoryPage> | null;
    failed: boolean;
};

// Survives closing and reopening the sheet while an aborted POST's verification read is pending or failed.
const uncertainRevisions = new Map<string, UncertainEntry>();

function uncertainKey(scope: PlantScope, outageId: number, revision: number) {
    return `${scope.tenant_id}:${scope.region_id}:${scope.plant_id}:${outageId}:${revision}`;
}

function CheckIcon() {
    return (
        <svg
            width="18"
            height="18"
            viewBox="0 0 20 20"
            fill="none"
            stroke="currentColor"
            strokeWidth="2.2"
            strokeLinecap="round"
            strokeLinejoin="round"
            aria-hidden="true"
            focusable="false"
        >
            <path d="M4.5 10.5l3.5 3.5 7.5-8" />
        </svg>
    );
}

function classifyAckError(
    error: unknown,
    revision: number,
    fallback: string,
): AckActionState {
    if (answerLost(error)) {
        return {
            status: "uncertain",
            revision,
            message: displayMessage(error, fallback),
        };
    }
    if (error instanceof ApiError) {
        if (error.code === "incident_closed") {
            return {
                status: "closed",
                revision,
                message: displayMessage(error, fallback),
            };
        }
        if (error.status === 403) {
            return {
                status: "forbidden",
                revision,
                message: displayMessage(error, fallback),
            };
        }
        if (error.status === 409) {
            return {
                status: "conflict",
                revision,
                message: displayMessage(error, fallback),
            };
        }
    }
    return {
        status: "error",
        revision,
        message: displayMessage(error, fallback),
    };
}

// Backend stores estimated_impact_mwh as a non-negative loss magnitude (>= 0) or null when uncomputable.
function formatImpactLoss(
    impactMwh: number | null | undefined,
    format: ReturnType<typeof useFormat>,
    units: ReturnType<typeof usePlantUnits>,
    unknownText: string,
): string {
    if (typeof impactMwh !== "number" || !Number.isFinite(impactMwh)) {
        return unknownText;
    }
    const signedLoss = impactMwh > 0 ? -impactMwh : 0;
    return `${format.signed(signedLoss * units.scale, units.summary_decimals)} ${units.energy}`;
}

function formatDeadline(
    deadline: DbpDeadline,
    t: ReturnType<typeof useTranslations<"OutageReceipt">>,
): string | null {
    if (deadline.kind === "deadline") {
        return t("deadlineBy", { time: deadline.clock });
    }
    if (deadline.kind === "aggregator") return t("deadlineAggregator");
    if (deadline.kind === "planned") return t("deadlinePlanned");
    return null;
}

function formatReceiptLine(
    ack: AcknowledgementRecord,
    timezone: string,
    format: ReturnType<typeof useFormat>,
    t: ReturnType<typeof useTranslations<"OutageReceipt">>,
): string {
    return t("seenByAt", {
        name: ack.is_revision_author
            ? `${ack.acknowledged_by.name} (${t("revisionAuthor")})`
            : ack.acknowledged_by.name,
        time: format.time(ack.acknowledged_at, timezone),
    });
}

function ReceiptStatusBanner({
    status,
    currentAck,
    closedOutage,
    revisionMismatch,
    unverified,
    timezone,
    ackBannerRef,
}: {
    status: AcknowledgementStatus;
    currentAck: AcknowledgementRecord | null;
    closedOutage: boolean;
    revisionMismatch: boolean;
    unverified: boolean;
    timezone: string;
    ackBannerRef: RefObject<HTMLDivElement | null>;
}) {
    const t = useTranslations("OutageReceipt");
    const format = useFormat();

    if (revisionMismatch) {
        return (
            <div
                className="pyra-ack-stale"
                data-ack-status="mismatch"
                role="alert"
            >
                {t("revisionMismatch")}
            </div>
        );
    }

    if (status === "acknowledged" && currentAck) {
        return (
            <div
                ref={ackBannerRef}
                tabIndex={-1}
                className="pyra-ack-done"
                data-ack-status="acknowledged"
            >
                <CheckIcon />
                <div>
                    <strong>{t("acknowledgedTitle")}</strong>
                    <p
                        className="fine"
                        data-revision-author={
                            currentAck.is_revision_author ? "true" : undefined
                        }
                    >
                        {formatReceiptLine(currentAck, timezone, format, t)}
                    </p>
                </div>
            </div>
        );
    }

    if (unverified) return null;

    if (closedOutage) {
        return (
            <p className="fine" data-ack-status="closed">
                {t("closedNoAck")}
            </p>
        );
    }

    if (status === "stale") {
        return (
            <div className="pyra-ack-stale" data-ack-status="stale">
                {t("staleNotice")}
            </div>
        );
    }

    return (
        <p className="fine" data-ack-status="pending">
            {t("pendingNotice")}
        </p>
    );
}

function AckErrorBanner({
    ackState,
    refreshing,
    onRefresh,
}: {
    ackState: AckActionState;
    refreshing: boolean;
    onRefresh?: () => void;
}) {
    const t = useTranslations("OutageReceipt");

    if (
        ackState.status === "forbidden" ||
        ackState.status === "error" ||
        ackState.status === "closed"
    ) {
        return (
            <div className="notice error" role="alert">
                <p>{ackState.message}</p>
            </div>
        );
    }
    if (ackState.status === "conflict" || ackState.status === "uncertain") {
        return (
            <div className="notice warning" role="alert">
                <p>
                    {ackState.status === "uncertain"
                        ? t("uncertainNotice")
                        : ackState.message}
                </p>
                {onRefresh && (
                    <button
                        type="button"
                        className="button secondary"
                        disabled={refreshing}
                        onClick={onRefresh}
                    >
                        {t("refreshOutage")}
                    </button>
                )}
            </div>
        );
    }
    return null;
}

function RefreshErrorBanner({
    error,
    refreshing,
    retryLabel,
    onRetry,
}: {
    error: string | undefined;
    refreshing: boolean;
    retryLabel: string;
    onRetry: () => void;
}) {
    if (!error) return null;
    return (
        <div className="notice error" role="alert">
            <p>{error}</p>
            <button
                type="button"
                className="button secondary"
                disabled={refreshing}
                onClick={onRetry}
            >
                {retryLabel}
            </button>
        </div>
    );
}

function ReceiptHistoryList({
    entries,
    timezone,
}: {
    entries: readonly AcknowledgementRecord[];
    timezone: string;
}) {
    const t = useTranslations("OutageReceipt");
    const format = useFormat();
    const units = usePlantUnits();

    if (entries.length === 0) return null;
    return (
        <details>
            <summary>{t("historySummary", { count: entries.length })}</summary>
            <ul className="pyra-history">
                {entries.map((entry) => (
                    <li
                        key={`${entry.revision_acknowledged}-${entry.acknowledged_at}`}
                        data-revision-author={
                            entry.is_revision_author ? "true" : undefined
                        }
                    >
                        v{entry.revision_acknowledged} ·{" "}
                        {formatReceiptLine(entry, timezone, format, t)} ·{" "}
                        {formatImpactLoss(
                            entry.estimated_impact_mwh,
                            format,
                            units,
                            MISSING,
                        )}
                    </li>
                ))}
            </ul>
        </details>
    );
}

function ReceiptFacts({
    periodText,
    impactSnapshot,
    impactText,
    deadlineText,
    revision,
}: {
    periodText: string;
    impactSnapshot: number | null;
    impactText: string;
    deadlineText: string | null;
    revision: number;
}) {
    const t = useTranslations("OutageReceipt");
    return (
        <dl className="pyra-facts">
            <div>
                <dt>{t("periodLabel")}</dt>
                <dd>{periodText}</dd>
            </div>
            <div>
                <dt>{t("impactLabel")}</dt>
                <dd data-impact-snapshot="">
                    {impactSnapshot === null
                        ? `${MISSING} (${t("impactUnknown")})`
                        : impactText}
                </dd>
            </div>
            {deadlineText && (
                <div>
                    <dt>{t("deadlineLabel")}</dt>
                    <dd data-dbp-deadline="">{deadlineText}</dd>
                </div>
            )}
            <div>
                <dt>{t("revisionLabel")}</dt>
                <dd>v{revision}</dd>
            </div>
        </dl>
    );
}

function resolveCurrentReceipt({
    outageRevision,
    ackState,
    historyData,
}: {
    outageRevision: number;
    ackState: AckActionState;
    historyData?: {
        revision: number;
        acknowledgement_status: AcknowledgementStatus;
        results: readonly AcknowledgementRecord[];
    };
}) {
    const scopedAck: AckActionState =
        ackState.status !== "idle" && ackState.revision === outageRevision
            ? ackState
            : { status: "idle" };
    const revisionMismatch = Boolean(
        historyData && historyData.revision !== outageRevision,
    );
    const serverCurrent =
        !revisionMismatch &&
        historyData?.acknowledgement_status === "acknowledged" &&
        historyData.results[0]?.revision_acknowledged === outageRevision
            ? historyData.results[0]
            : null;
    const confirmedAck =
        scopedAck.status === "confirmed" &&
        scopedAck.ack.revision_acknowledged === outageRevision
            ? scopedAck.ack
            : null;
    const currentAck = confirmedAck ?? serverCurrent;
    const status: AcknowledgementStatus = currentAck
        ? "acknowledged"
        : revisionMismatch
          ? "pending"
          : (historyData?.acknowledgement_status ?? "pending");
    return { scopedAck, revisionMismatch, currentAck, status };
}

function isMountVerified(
    entry: UncertainEntry | undefined,
    history: {
        answered: boolean;
        fetching: boolean;
        error?: string;
        data?: { revision: number };
    },
    revision: number,
): boolean {
    return Boolean(
        entry &&
        !entry.pending &&
        history.answered &&
        !history.fetching &&
        !history.error &&
        history.data?.revision === revision,
    );
}

function deriveReceiptFlags({
    outageStatus,
    scopedAck,
    revisionMismatch,
    status,
    isPersonalMember,
    refreshing,
    entry,
    mountVerified,
    hasHistoryError,
}: {
    outageStatus: OutageCardRow["status"];
    scopedAck: AckActionState;
    revisionMismatch: boolean;
    status: AcknowledgementStatus;
    isPersonalMember: boolean;
    refreshing: boolean;
    entry: UncertainEntry | undefined;
    mountVerified: boolean;
    hasHistoryError: boolean;
}) {
    const closedOutage =
        outageStatus === "cancelled" ||
        outageStatus === "resolved" ||
        scopedAck.status === "closed";
    const showAckButton =
        isPersonalMember &&
        !closedOutage &&
        !revisionMismatch &&
        status !== "acknowledged";
    const ackDisabled =
        scopedAck.status === "sending" ||
        scopedAck.status === "conflict" ||
        scopedAck.status === "forbidden";
    const stillUncertain = Boolean(entry) && !mountVerified;
    const effectiveAck: AckActionState =
        mountVerified && scopedAck.status === "uncertain"
            ? { status: "idle" }
            : scopedAck;
    const unverified =
        refreshing ||
        stillUncertain ||
        hasHistoryError ||
        effectiveAck.status === "uncertain" ||
        effectiveAck.status === "conflict";
    const shareBlocked =
        scopedAck.status === "sending" || revisionMismatch || unverified;
    return {
        closedOutage,
        showAckButton,
        ackDisabled,
        effectiveAck,
        unverified,
        shareBlocked,
    };
}

export function OutageReceiptSheet({
    outage,
    title,
    scope,
    timezone,
    onClose,
    onReload,
}: {
    outage: OutageCardRow;
    title: string;
    scope: PlantScope;
    timezone: string;
    onClose: () => void;
    onReload?: () => void;
}) {
    const t = useTranslations("OutageReceipt");
    const common = useTranslations("Common");
    const format = useFormat();
    const plant = useExportPlant();
    const units = usePlantUnits();
    const isPersonalMember = useWorkspaceMembership() !== undefined;
    const id = useId();
    const dialogRef = useRef<HTMLDialogElement>(null);
    const closeButtonRef = useRef<HTMLButtonElement>(null);
    const ackBannerRef = useRef<HTMLDivElement>(null);
    const mismatchReloadKeyRef = useRef<string | null>(null);
    const mountedRef = useRef(true);
    useEffect(() => {
        mountedRef.current = true;
        return () => {
            mountedRef.current = false;
        };
    }, []);
    const revKey = uncertainKey(scope, outage.id, outage.revision);
    const [ackState, setAckState] = useState<AckActionState>(() =>
        uncertainRevisions.has(revKey)
            ? { status: "uncertain", revision: outage.revision, message: "" }
            : { status: "idle" },
    );
    const [copyState, setCopyState] = useState<CopyFeedback>("idle");
    const [cardState, setCardState] = useState<"idle" | "busy" | "failed">(
        "idle",
    );
    const [refreshing, setRefreshing] = useState(() =>
        Boolean(uncertainRevisions.get(revKey)?.pending),
    );

    const history = useApiQuery(HISTORY_PATH, {
        path: { ...scope, incident_id: outage.id },
    });

    useLayoutEffect(() => {
        const dialog = dialogRef.current;
        if (!dialog) return;
        if (!dialog.open) dialog.showModal();
        closeButtonRef.current?.focus();
    }, []);

    const { scopedAck, revisionMismatch, currentAck, status } =
        resolveCurrentReceipt({
            outageRevision: outage.revision,
            ackState,
            historyData: history.data,
        });

    useEffect(() => {
        if (!revisionMismatch || !history.data) return;
        const key = `${outage.id}:${outage.revision}:${history.data.revision}`;
        if (mismatchReloadKeyRef.current === key) return;
        mismatchReloadKeyRef.current = key;
        void history.reload().catch(() => {});
        onReload?.();
    }, [revisionMismatch, outage.id, outage.revision, history, onReload]);

    function applyVerifiedHistory(
        refreshed: HistoryPage,
        expectedRevision: number,
        key: string,
        clearOnPending: boolean,
    ) {
        if (refreshed.revision !== expectedRevision) return;
        uncertainRevisions.delete(key);
        if (
            refreshed.acknowledgement_status === "acknowledged" &&
            refreshed.results[0]?.revision_acknowledged === expectedRevision
        ) {
            setAckState({
                status: "confirmed",
                revision: expectedRevision,
                ack: refreshed.results[0],
            });
            queueMicrotask(() => ackBannerRef.current?.focus());
            onReload?.();
        } else if (clearOnPending) {
            setAckState({ status: "idle" });
        }
    }

    const onPendingSettled = useEffectEvent((refreshed: HistoryPage) =>
        applyVerifiedHistory(refreshed, outage.revision, revKey, true),
    );

    const entry = uncertainRevisions.get(revKey);
    const mountVerified = isMountVerified(entry, history, outage.revision);

    useEffect(() => {
        if (!entry?.pending) return;
        let cancelled = false;
        void entry.pending
            .then(
                (refreshed) => {
                    if (!cancelled) onPendingSettled(refreshed);
                },
                () => {
                    // Failed read keeps uncertainRevisions entry and surfaces history.error.
                },
            )
            .finally(() => {
                if (!cancelled) setRefreshing(false);
            });
        return () => {
            cancelled = true;
        };
    }, [revKey, entry]);

    useEffect(() => {
        if (mountVerified) uncertainRevisions.delete(revKey);
    }, [mountVerified, revKey]);

    const sending = scopedAck.status === "sending";
    const requestClose = () => {
        if (sending) return;
        const dialog = dialogRef.current;
        if (dialog?.open) dialog.close();
        else onClose();
    };

    const serverHistory = history.data?.results ?? [];
    const deadlineText = formatDeadline(dbpDeadlineOf(outage), t);
    const periodText = outage.ends_at
        ? format.period(outage.starts_at, outage.ends_at, timezone)
        : t("ongoingFrom", { time: format.time(outage.starts_at, timezone) });
    // Current impact belongs strictly to the matching revision's acknowledgement; never leak prior revisions.
    const impactSnapshot = currentAck?.estimated_impact_mwh ?? null;
    const impactText = formatImpactLoss(
        impactSnapshot,
        format,
        units,
        t("impactUnknown"),
    );
    const {
        closedOutage,
        showAckButton,
        ackDisabled,
        effectiveAck,
        unverified,
        shareBlocked,
    } = deriveReceiptFlags({
        outageStatus: outage.status,
        scopedAck,
        revisionMismatch,
        status,
        isPersonalMember,
        refreshing,
        entry,
        mountVerified,
        hasHistoryError: Boolean(history.error),
    });
    const receiptSummary = currentAck
        ? formatReceiptLine(currentAck, timezone, format, t)
        : closedOutage
          ? t("closedNoAck")
          : status === "stale"
            ? t("staleShort")
            : t("pendingShort");

    function trackUncertainReload(
        expectedRevision: number,
        key: string,
        clearOnPending: boolean,
    ) {
        const pending = history.reload();
        uncertainRevisions.set(key, { pending, failed: false });
        return pending.then(
            (refreshed) => {
                if (refreshed.revision === expectedRevision) {
                    uncertainRevisions.delete(key);
                } else {
                    uncertainRevisions.set(key, {
                        pending: null,
                        failed: true,
                    });
                }
                if (mountedRef.current) {
                    applyVerifiedHistory(
                        refreshed,
                        expectedRevision,
                        key,
                        clearOnPending,
                    );
                }
            },
            () => {
                uncertainRevisions.set(key, { pending: null, failed: true });
            },
        );
    }

    async function handleAcknowledge() {
        if (!showAckButton || ackDisabled) return;
        const expectedRevision = outage.revision;
        const key = uncertainKey(scope, outage.id, expectedRevision);
        setAckState({ status: "sending", revision: expectedRevision });
        try {
            const confirmed = await api.post(ACKNOWLEDGE_PATH, {
                path: { ...scope, incident_id: outage.id },
                body: { expected_revision: expectedRevision },
            });
            uncertainRevisions.delete(key);
            setAckState({
                status: "confirmed",
                revision: expectedRevision,
                ack: confirmed,
            });
            queueMicrotask(() => ackBannerRef.current?.focus());
            void history.reload().catch(() => {});
            onReload?.();
        } catch (error) {
            const next = classifyAckError(
                error,
                expectedRevision,
                t("ackFailed"),
            );
            setAckState(next);
            if (next.status === "uncertain") {
                setRefreshing(true);
                try {
                    await trackUncertainReload(expectedRevision, key, false);
                } finally {
                    setRefreshing(false);
                }
            }
        }
    }

    async function handleCopy() {
        if (shareBlocked) return;
        const text = buildWhatsappSummary({
            plantName: plant.name,
            title,
            periodLabel: t("periodLabel"),
            periodValue: periodText,
            deadlineLabel: deadlineText ? t("deadlineLabel") : undefined,
            deadlineValue: deadlineText ?? undefined,
            impactLabel: t("impactLabel"),
            impactValue: impactText,
            receiptLabel: t("receiptLabel"),
            receiptValue: receiptSummary,
            boundaryNote: t("boundaryNote"),
        });
        try {
            await navigator.clipboard.writeText(text);
            setCopyState("copied");
        } catch {
            setCopyState("failed");
        }
    }

    async function handleDownloadCard() {
        if (shareBlocked || cardState === "busy") return;
        setCardState("busy");
        try {
            const { downloadOutageShareCard } =
                await import("./outage-share-card");
            await downloadOutageShareCard({
                plantName: plant.name,
                title,
                period: `${t("periodLabel")}: ${periodText}`,
                deadline: deadlineText
                    ? `${t("deadlineLabel")}: ${deadlineText}`
                    : null,
                impact: `${t("impactLabel")}: ${impactText}`,
                receipt: `${t("receiptLabel")}: ${receiptSummary}`,
                boundary: t("boundaryNote"),
                filename: `${exportStem(plant)}-outage-${outage.id}.png`,
            });
            setCardState("idle");
        } catch {
            setCardState("failed");
        }
    }

    async function handleRefreshAll() {
        if (refreshing) return;
        const expectedRevision = outage.revision;
        const key = uncertainKey(scope, outage.id, expectedRevision);
        setRefreshing(true);
        onReload?.();
        try {
            await trackUncertainReload(expectedRevision, key, true);
        } finally {
            setRefreshing(false);
        }
    }

    return (
        <dialog
            ref={dialogRef}
            className="pyra-sheet"
            aria-labelledby={`${id}-title`}
            aria-busy={sending || undefined}
            data-outage-receipt-sheet={outage.id}
            onCancel={(event) => {
                event.preventDefault();
                requestClose();
            }}
            onClose={() => {
                if (!sending) onClose();
            }}
        >
            <div className="pyra-sheet-body">
                <div className="pyra-sheet-head">
                    <div>
                        <h1 id={`${id}-title`}>{title}</h1>
                        <p className="fine">{plant.name}</p>
                    </div>
                    <button
                        ref={closeButtonRef}
                        type="button"
                        className="pyra-close-btn"
                        aria-label={t("close")}
                        disabled={sending}
                        onClick={requestClose}
                    >
                        ×
                    </button>
                </div>

                <p className="sr-only" role="status">
                    {sending ? t("sendingAck") : ""}
                </p>

                {history.loading ? (
                    <SkeletonRows
                        variant="outage-row"
                        count={2}
                        label={t("loading")}
                    />
                ) : history.error && !history.data ? (
                    <div className="notice error" role="alert">
                        <p>{history.error}</p>
                        <button
                            type="button"
                            className="button secondary"
                            onClick={history.retry}
                        >
                            {common("retry")}
                        </button>
                    </div>
                ) : (
                    <>
                        <ReceiptFacts
                            periodText={periodText}
                            impactSnapshot={impactSnapshot}
                            impactText={impactText}
                            deadlineText={deadlineText}
                            revision={outage.revision}
                        />

                        <ReceiptStatusBanner
                            status={status}
                            currentAck={currentAck}
                            closedOutage={closedOutage}
                            revisionMismatch={revisionMismatch}
                            unverified={unverified}
                            timezone={timezone}
                            ackBannerRef={ackBannerRef}
                        />

                        <AckErrorBanner
                            ackState={effectiveAck}
                            refreshing={refreshing}
                            onRefresh={() => void handleRefreshAll()}
                        />

                        <RefreshErrorBanner
                            error={history.error}
                            refreshing={refreshing}
                            retryLabel={common("retry")}
                            onRetry={() => void handleRefreshAll()}
                        />

                        <div className="pyra-sheet-actions">
                            {showAckButton && (
                                <button
                                    type="button"
                                    className="button"
                                    aria-busy={sending || undefined}
                                    disabled={ackDisabled}
                                    onClick={() => void handleAcknowledge()}
                                >
                                    {sending ? t("sendingAck") : t("ackButton")}
                                </button>
                            )}
                            <button
                                type="button"
                                className="button secondary"
                                disabled={shareBlocked}
                                onClick={() => void handleCopy()}
                            >
                                {copyState === "copied"
                                    ? t("copied")
                                    : t("copySummary")}
                            </button>
                            <button
                                type="button"
                                className="button secondary"
                                disabled={shareBlocked || cardState === "busy"}
                                onClick={() => void handleDownloadCard()}
                            >
                                {t("downloadCard")}
                            </button>
                        </div>

                        {copyState === "failed" && (
                            <p className="fine" role="alert">
                                {t("copyFailed")}
                            </p>
                        )}
                        {cardState === "failed" && (
                            <p className="fine" role="alert">
                                {t("cardFailed")}
                            </p>
                        )}

                        <p className="fine">{t("boundaryNote")}</p>
                        <p className="fine">{t("selfAckNote")}</p>

                        <ReceiptHistoryList
                            entries={serverHistory}
                            timezone={timezone}
                        />
                    </>
                )}
            </div>
        </dialog>
    );
}

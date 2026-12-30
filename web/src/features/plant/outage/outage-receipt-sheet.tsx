"use client";
import { useTranslations } from "next-intl";
import {
    useEffect,
    useId,
    useLayoutEffect,
    useRef,
    useState,
    type RefObject,
} from "react";
import { useWorkspaceMembership } from "@/features/workspace/workspace-shell";
import type { PlantScope } from "@/lib/api";
import { api } from "@/lib/api/client";
import { answerLost, ApiError, displayMessage } from "@/lib/api/errors";
import { cadence, useApiQuery } from "@/lib/api/query";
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
    outage,
    ackState,
    historyData,
    historyFailed,
    isPersonalMember,
}: {
    outage: OutageCardRow;
    ackState: AckActionState;
    historyData?: {
        revision: number;
        acknowledgement_status: AcknowledgementStatus;
        results: readonly AcknowledgementRecord[];
    };
    historyFailed: boolean;
    isPersonalMember: boolean;
}) {
    const outageRevision = outage.revision;
    // A lost answer drops the stored history, so history on hand was read after it and settles it.
    const settled = ackState.status === "uncertain" && historyData;
    const scopedAck: AckActionState =
        ackState.status !== "idle" &&
        ackState.revision === outageRevision &&
        !settled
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
    const closedOutage =
        outage.status === "cancelled" ||
        outage.status === "resolved" ||
        scopedAck.status === "closed";
    const showAckButton =
        isPersonalMember &&
        !closedOutage &&
        !revisionMismatch &&
        status !== "acknowledged";
    const sending = scopedAck.status === "sending";
    const conflict = scopedAck.status === "conflict";
    const ackDisabled = sending || conflict || scopedAck.status === "forbidden";
    // A receipt once read stands; that nobody gave one needs a read that succeeded.
    const unverified =
        conflict || (!currentAck && (!historyData || historyFailed));
    const shareBlocked = sending || revisionMismatch || unverified;
    return {
        scopedAck,
        revisionMismatch,
        currentAck,
        status,
        closedOutage,
        showAckButton,
        sending,
        conflict,
        ackDisabled,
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
    const [ackState, setAckState] = useState<AckActionState>({
        status: "idle",
    });
    const [copyState, setCopyState] = useState<CopyFeedback>("idle");
    const [cardState, setCardState] = useState<"idle" | "busy" | "failed">(
        "idle",
    );
    // Each opening reads for itself: an answer kept from an earlier one could deny a receipt given since.
    const [opening] = useState(() => crypto.randomUUID());
    const history = useApiQuery(
        HISTORY_PATH,
        { path: { ...scope, incident_id: outage.id } },
        { cacheKey: [opening], poll: cadence.live },
    );

    useLayoutEffect(() => {
        const dialog = dialogRef.current;
        if (!dialog) return;
        if (!dialog.open) dialog.showModal();
        closeButtonRef.current?.focus();
    }, []);

    const {
        scopedAck,
        revisionMismatch,
        currentAck,
        status,
        closedOutage,
        showAckButton,
        sending,
        conflict,
        ackDisabled,
        unverified,
        shareBlocked,
    } = resolveCurrentReceipt({
        outage,
        ackState,
        historyData: history.data,
        historyFailed: Boolean(history.error),
        isPersonalMember,
    });

    useEffect(() => {
        if (!revisionMismatch || !history.data) return;
        const key = `${outage.id}:${outage.revision}:${history.data.revision}`;
        if (mismatchReloadKeyRef.current === key) return;
        mismatchReloadKeyRef.current = key;
        void history.reload().catch(() => {});
        onReload?.();
    }, [revisionMismatch, outage.id, outage.revision, history, onReload]);

    const recovered = ackState.status === "uncertain" && currentAck !== null;
    useEffect(() => {
        if (recovered) ackBannerRef.current?.focus();
    }, [recovered]);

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
    const receiptSummary = currentAck
        ? formatReceiptLine(currentAck, timezone, format, t)
        : closedOutage
          ? t("closedNoAck")
          : status === "stale"
            ? t("staleShort")
            : t("pendingShort");

    function readAgain() {
        onReload?.();
        history.discard();
    }

    async function handleAcknowledge() {
        if (!showAckButton || ackDisabled) return;
        const expectedRevision = outage.revision;
        setAckState({ status: "sending", revision: expectedRevision });
        try {
            const confirmed = await api.post(ACKNOWLEDGE_PATH, {
                path: { ...scope, incident_id: outage.id },
                body: { expected_revision: expectedRevision },
            });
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
            if (next.status === "uncertain") readAgain();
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

                {history.loading && scopedAck.status === "idle" ? (
                    <SkeletonRows
                        variant="outage-row"
                        count={2}
                        label={t("loading")}
                    />
                ) : history.error &&
                  !history.data &&
                  scopedAck.status === "idle" ? (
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
                            ackState={scopedAck}
                            refreshing={history.loading}
                            onRefresh={() => {
                                if (conflict) setAckState({ status: "idle" });
                                readAgain();
                            }}
                        />

                        {scopedAck.status !== "uncertain" && (
                            <RefreshErrorBanner
                                error={history.error}
                                refreshing={history.fetching}
                                retryLabel={common("retry")}
                                onRetry={history.retry}
                            />
                        )}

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

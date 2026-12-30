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
    type CopyFeedback,
    type DbpDeadline,
    type OutageCardRow,
} from "./outage-receipt-model";
import { carriesReceipt, receiptOf, type Receipt } from "./receipt-rule";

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
    receipt,
    closedOutage,
    timezone,
    ackBannerRef,
}: {
    receipt: Receipt;
    closedOutage: boolean;
    timezone: string;
    ackBannerRef: RefObject<HTMLDivElement | null>;
}) {
    const t = useTranslations("OutageReceipt");
    const format = useFormat();

    if (receipt.kind === "seen") {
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
                            receipt.ack.is_revision_author ? "true" : undefined
                        }
                    >
                        {formatReceiptLine(receipt.ack, timezone, format, t)}
                    </p>
                </div>
            </div>
        );
    }

    if (receipt.kind !== "nobody") return null;

    if (closedOutage) {
        return (
            <p className="fine" data-ack-status="closed">
                {t("closedNoAck")}
            </p>
        );
    }

    if (receipt.stale) {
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
    changed,
    refreshing,
    onRefresh,
}: {
    ackState: AckActionState;
    changed: boolean;
    refreshing: boolean;
    onRefresh: () => void;
}) {
    const t = useTranslations("OutageReceipt");

    if (changed || ackState.status === "uncertain") {
        return (
            <div className="notice warning" role="alert">
                <p>
                    {ackState.status === "conflict"
                        ? ackState.message
                        : t(changed ? "revisionMismatch" : "uncertainNotice")}
                </p>
                <button
                    type="button"
                    className="button secondary"
                    disabled={refreshing}
                    onClick={onRefresh}
                >
                    {t("refreshOutage")}
                </button>
            </div>
        );
    }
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

// The outage comes from its list and its receipts from a read of their own, so the two can disagree.
function useOutageReceipt(
    outage: OutageCardRow,
    scope: PlantScope,
    onReload: () => void,
) {
    const t = useTranslations("OutageReceipt");
    const { revision } = outage;
    const [ackState, setAckState] = useState<AckActionState>({
        status: "idle",
    });
    // Each opening reads for itself: an answer kept from an earlier one could deny a receipt given since.
    const [opening] = useState(() => crypto.randomUUID());
    const history = useApiQuery(
        HISTORY_PATH,
        { path: { ...scope, incident_id: outage.id } },
        { cacheKey: [opening], poll: cadence.live },
    );
    const action: AckActionState =
        ackState.status !== "idle" && ackState.revision === revision
            ? ackState
            : { status: "idle" };
    const receipt = receiptOf(outage, action, history);

    // An answer read after the lost one settles it; a refused read ends whatever was answered before.
    if (
        (action.status === "uncertain" && history.data) ||
        (history.denied && !["idle", "sending"].includes(action.status))
    )
        setAckState({ status: "idle" });

    // Whichever of the two is behind is read again once.
    const readRevision = history.data?.revision;
    const behind =
        receipt.kind === "unknown" &&
        readRevision !== undefined &&
        (readRevision < revision || carriesReceipt(outage));
    const catchUp = useEffectEvent(() => {
        if (behind) history.retry();
        else if (readRevision !== undefined && readRevision > revision)
            onReload();
    });
    useEffect(() => {
        catchUp();
    }, [behind, readRevision, revision]);

    // The reload covers the whole workspace, these receipts with it.
    function readAgain() {
        onReload();
        if (receipt.kind !== "changed") history.discard();
    }

    async function acknowledge() {
        setAckState({ status: "sending", revision });
        try {
            const ack = await api.post(ACKNOWLEDGE_PATH, {
                path: { ...scope, incident_id: outage.id },
                body: { expected_revision: revision },
            });
            setAckState({ status: "confirmed", revision, ack });
            onReload();
        } catch (error) {
            const next = classifyAckError(error, revision, t("ackFailed"));
            setAckState(next);
            // Whether a refusal is of the outage itself, only its receipts read afresh can tell.
            const refused =
                error instanceof ApiError && [403, 404].includes(error.status);
            if (refused || next.status === "uncertain") readAgain();
        }
    }

    return { action, receipt, history, acknowledge, readAgain };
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
    onReload: () => void;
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
    // The button a member pressed goes once a receipt stands, so focus moves to that receipt.
    const pressedRef = useRef(false);
    const [copyState, setCopyState] = useState<CopyFeedback>("idle");
    const [cardState, setCardState] = useState<"idle" | "busy" | "failed">(
        "idle",
    );
    const { action, receipt, history, acknowledge, readAgain } =
        useOutageReceipt(outage, scope, onReload);

    useLayoutEffect(() => {
        const dialog = dialogRef.current;
        if (!dialog) return;
        if (!dialog.open) dialog.showModal();
        closeButtonRef.current?.focus();
    }, []);

    const currentAck = receipt.kind === "seen" ? receipt.ack : null;
    const changed = receipt.kind === "changed";
    const sending = action.status === "sending";
    const uncertain = action.status === "uncertain";
    const shareable = receipt.kind === "seen" || receipt.kind === "nobody";
    const closedOutage =
        outage.status === "cancelled" ||
        outage.status === "resolved" ||
        action.status === "closed";
    const showAckButton = isPersonalMember && !closedOutage && !currentAck;
    const ackDisabled = sending || changed || action.status === "forbidden";

    useEffect(() => {
        if (!currentAck || !pressedRef.current) return;
        pressedRef.current = false;
        ackBannerRef.current?.focus();
    }, [currentAck]);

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
    function handleAcknowledge() {
        if (!showAckButton || ackDisabled) return;
        pressedRef.current = true;
        void acknowledge();
    }

    function sharedReceipt() {
        if (currentAck)
            return formatReceiptLine(currentAck, timezone, format, t);
        if (closedOutage) return t("closedNoAck");
        return receipt.kind === "nobody" && receipt.stale
            ? t("staleShort")
            : t("pendingShort");
    }

    async function handleCopy() {
        if (!shareable) return;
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
            receiptValue: sharedReceipt(),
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
        if (!shareable || cardState === "busy") return;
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
                receipt: `${t("receiptLabel")}: ${sharedReceipt()}`,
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

                {history.loading && action.status === "idle" ? (
                    <SkeletonRows
                        variant="outage-row"
                        count={2}
                        label={t("loading")}
                    />
                ) : history.error &&
                  !history.data &&
                  action.status === "idle" ? (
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
                            receipt={receipt}
                            closedOutage={closedOutage}
                            timezone={timezone}
                            ackBannerRef={ackBannerRef}
                        />

                        <AckErrorBanner
                            ackState={action}
                            changed={changed}
                            refreshing={history.fetching}
                            onRefresh={readAgain}
                        />

                        {!uncertain && !changed && (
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
                                    onClick={handleAcknowledge}
                                >
                                    {sending ? t("sendingAck") : t("ackButton")}
                                </button>
                            )}
                            <button
                                type="button"
                                className="button secondary"
                                disabled={!shareable}
                                onClick={() => void handleCopy()}
                            >
                                {copyState === "copied"
                                    ? t("copied")
                                    : t("copySummary")}
                            </button>
                            <button
                                type="button"
                                className="button secondary"
                                disabled={!shareable || cardState === "busy"}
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

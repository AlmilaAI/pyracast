"use client";
import { useTranslations } from "next-intl";
import { useEffect, useEffectEvent, useId, useRef } from "react";
import type { PlantScope } from "@/lib/api";
import { api } from "@/lib/api/client";
import { ApiError, UnconfirmedError } from "@/lib/api/errors";
import type { Vocabulary } from "@/lib/vocabulary";
import { useFormat } from "@/lib/format/use-format";
import { serverTrim, useAttempt } from "@/lib/idempotency";
import { revertOutcome } from "@/lib/production";
import { ControlField, UnconfirmedNotice, WriteFailure } from "@/ui/form";
import { usePlantUnits } from "@/ui/plant-units";
import { useRevertOutcomeText } from "@/ui/revert-outcome";
import { Notice } from "@/ui/ui";
import { useLabel } from "@/ui/vocabulary";
import type { EnergyUnit, Interval } from "./model";
import {
    batchPreviewOutcomes,
    effectiveRevertFor,
    fieldRefusals,
    needsBatchPreview,
    previewChanges,
    proposalChanges,
    proposalUnit,
    refusals,
    type StagedChange,
} from "./proposal";
import type { Controls, Proposal, Screen, ScreenEvent } from "./screen";

type ProposalBody = {
    configuration_id: number;
    unit: EnergyUnit;
    changes: ReturnType<typeof proposalChanges>;
    reason: string;
};

export function ProposalDraft({
    scope,
    configuration,
    draft,
    controls,
    rows,
    intervalLabel,
    request,
    onEvent,
    onEdit,
    onRemove,
    onReturn,
    onDiscard,
    onReload,
    onSent,
}: {
    scope: PlantScope;
    configuration: number;
    draft: Proposal;
    controls: Controls;
    // The rows of the shown day.
    rows: Interval[] | undefined;
    intervalLabel: (bounds: Pick<Interval, "starts_at" | "ends_at">) => string;
    // Applies an event to the screen and returns the next state, or null when the event is refused.
    request: (event: ScreenEvent) => Screen | null;
    onEvent: (event: ScreenEvent) => void;
    onEdit: (key: string) => void;
    onRemove: (key: string) => void;
    onReturn: () => void;
    onDiscard: () => void;
    onReload: () => Promise<unknown>;
    onSent: (status: Vocabulary["ChangeRequestStatus"]) => void;
}) {
    const t = useTranslations("ChangeRequests");
    const history = useTranslations("ProductionHistory");
    const configText = useTranslations("PlantConfiguration");
    const format = useFormat();
    const units = usePlantUnits();
    const draftDay = format.day(draft.day);
    const label = useLabel();
    const revertText = useRevertOutcomeText(units);
    const attempt = useAttempt<ProposalBody>();
    const headingId = useId();
    const heldId = useId();
    const heading = useRef<HTMLHeadingElement>(null);
    const reasonRef = useRef<HTMLTextAreaElement>(null);
    const running = useRef(false);
    const { items, send, batchPreview } = draft;
    const count = items.length;
    const sending = send.status === "sending";
    const held = controls.held.size > 0;
    const previewSignature =
        batchPreview.status === "loading" ? batchPreview.signature : null;
    const previewAttempt =
        batchPreview.status === "loading" ? batchPreview.attempt : 0;
    const requestPreview = useEffectEvent((signature: string) => {
        const snapshot = items;
        const unit = proposalUnit(snapshot, draft.unit);
        return api
            .post(
                "/api/tenants/{tenant_id}/regions/{region_id}/plants/{plant_id}/production/changes/preview/",
                {
                    path: scope,
                    body: {
                        configuration_id: configuration,
                        unit,
                        changes: previewChanges(snapshot, draft.unit),
                    },
                },
            )
            .then((result) => ({
                signature,
                outcomes: batchPreviewOutcomes(snapshot, result.changes),
            }));
    });
    const finishPreview = useEffectEvent(
        (
            signature: string,
            outcomes: ReturnType<typeof batchPreviewOutcomes>,
        ) => onEvent({ type: "previewLoaded", signature, outcomes }),
    );
    const failPreview = useEffectEvent((signature: string, error: unknown) => {
        onEvent({ type: "previewFailed", signature, error });
        if (
            error instanceof ApiError &&
            (error.status === 400 || error.status === 409) &&
            error.code !== "session_changed"
        )
            void onReload().catch(() => undefined);
    });
    useEffect(() => {
        if (previewSignature === null || controls.away) return;
        let active = true;
        void requestPreview(previewSignature)
            .then(({ signature, outcomes }) => {
                if (active) finishPreview(signature, outcomes);
            })
            .catch((error: unknown) => {
                if (active) failPreview(previewSignature, error);
            });
        return () => {
            active = false;
        };
    }, [previewSignature, previewAttempt, controls.away, configuration]);
    const refused = (item: StagedChange) =>
        send.status === "failed"
            ? send.refusals.find((refusal) => refusal.key === item.key)
            : undefined;
    const reasonError =
        send.status === "reason_missing"
            ? t("reasonRequired")
            : send.status === "failed"
              ? send.fields.reason
              : undefined;
    useEffect(() => {
        if (send.status === "reason_missing") reasonRef.current?.focus();
    }, [send]);

    const bodyOf = ({
        unit,
        items,
        reason,
        batchPreview,
    }: Proposal): ProposalBody => ({
        configuration_id: configuration,
        unit: proposalUnit(items, unit),
        changes: proposalChanges(items, batchPreview, unit),
        reason: serverTrim(reason),
    });

    async function submit() {
        if (running.current) return;
        const sent = request({ type: "send", rows })?.draft;
        if (sent?.send.status !== "sending") return;
        running.current = true;
        const body = bodyOf(sent);
        const sending = attempt.next(body);
        try {
            const proposal = await api.post(
                "/api/tenants/{tenant_id}/regions/{region_id}/plants/{plant_id}/change-requests/production/",
                {
                    path: scope,
                    body: { ...body, idempotency_key: sending.key },
                },
            );
            attempt.settle(sending);
            onSent(proposal.status);
        } catch (error) {
            attempt.settle(sending, error);
            onEvent({
                type: "sendFailed",
                error,
                refusals: refusals(error, sent.items),
                fields: fieldRefusals(error),
            });
            // A refusal of what was sent shows the current rows, so the stale items are named.
            if (
                error instanceof UnconfirmedError ||
                (error instanceof ApiError &&
                    (error.status === 400 || error.status === 409) &&
                    error.code !== "session_changed")
            )
                void onReload().catch(() => undefined);
            if (
                error instanceof ApiError &&
                error.status === 409 &&
                error.code === "production_revision_changed" &&
                needsBatchPreview(sent.items)
            )
                onEvent({ type: "reloadPreview" });
        } finally {
            running.current = false;
        }
    }

    return (
        <section
            className="production-proposal"
            aria-labelledby={headingId}
            aria-busy={sending}
        >
            <h3 id={headingId} ref={heading} tabIndex={-1}>
                {t("draftTitle")}
            </h3>
            <p className="fine">
                {t("intervals", { count })} · {draftDay}. {t("draftDayLocked")}
            </p>
            {controls.away && (
                <Notice>{t("draftOtherDay", { day: draftDay })}</Notice>
            )}
            {units.energy !== draft.unit && (
                <Notice>
                    {configText("unitChangedDuringEdit", {
                        current: units.energy,
                        form: draft.unit,
                    })}
                </Notice>
            )}
            <ul className="production-proposal-items">
                {items.map((item) => {
                    const interval = intervalLabel(item);
                    const refusal = refused(item);
                    const outcome =
                        item.action === "revert"
                            ? revertOutcome(
                                  effectiveRevertFor(
                                      item,
                                      items,
                                      batchPreview,
                                      draft.unit,
                                  ),
                                  item,
                              )
                            : null;
                    return (
                        <li key={item.key}>
                            <span>
                                <strong>{interval}</strong>{" "}
                                {item.action === "set"
                                    ? `${
                                          item.preservedEnergyMwh !== undefined
                                              ? format.hourlyQuantity(
                                                    item.preservedEnergyMwh,
                                                    {
                                                        scale:
                                                            draft.unit === "kWh"
                                                                ? 1000
                                                                : 1,
                                                        hourly_decimals:
                                                            draft.decimals,
                                                        energy: draft.unit,
                                                    },
                                                )
                                              : format.hourlyQuantity(
                                                    item.energy,
                                                    {
                                                        scale: 1,
                                                        hourly_decimals:
                                                            draft.decimals,
                                                        energy: draft.unit,
                                                    },
                                                )
                                      } · ${label("ObservationQuality", item.quality)}`
                                    : history("remove_correction")}
                            </span>
                            {item.action === "revert" && outcome && (
                                <span className="fine">
                                    {revertText(outcome, intervalLabel)}
                                </span>
                            )}
                            {controls.stale.has(item.key) && (
                                <span className="field-error">
                                    {controls.held.has(item.key)
                                        ? t("stagedPending")
                                        : t("stagedChanged")}
                                </span>
                            )}
                            {refusal && (
                                <span className="field-error">
                                    {refusal.message}
                                </span>
                            )}
                            <span className="button-group">
                                <button
                                    className="button secondary"
                                    type="button"
                                    aria-label={t("editStagedInterval", {
                                        interval,
                                    })}
                                    disabled={!controls.editable.has(item.key)}
                                    onClick={() => onEdit(item.key)}
                                >
                                    {t("editStaged")}
                                </button>
                                <button
                                    className="button secondary"
                                    type="button"
                                    aria-label={t("removeStagedInterval", {
                                        interval,
                                    })}
                                    disabled={!controls.remove}
                                    onClick={() => {
                                        onRemove(item.key);
                                        if (count > 1) heading.current?.focus();
                                    }}
                                >
                                    {t("removeStaged")}
                                </button>
                            </span>
                        </li>
                    );
                })}
            </ul>
            <form
                onSubmit={(event) => {
                    event.preventDefault();
                    void submit();
                }}
            >
                <ControlField label={t("reason")} error={reasonError}>
                    {(describedBy) => (
                        <textarea
                            ref={reasonRef}
                            required
                            maxLength={500}
                            aria-describedby={describedBy}
                            aria-invalid={reasonError ? true : undefined}
                            value={draft.reason}
                            disabled={!controls.reason}
                            onChange={(event) =>
                                onEvent({
                                    type: "reason",
                                    text: event.target.value,
                                })
                            }
                        />
                    )}
                </ControlField>
                {batchPreview.status === "loading" && (
                    <p className="fine" role="status">
                        {t("checkingOutcome")}
                    </p>
                )}
                {batchPreview.status === "failed" && (
                    <div>
                        {send.status !== "failed" && (
                            <WriteFailure error={batchPreview.error} />
                        )}
                        <button
                            className="button secondary"
                            type="button"
                            onClick={() => {
                                onEvent({ type: "reloadPreview" });
                                void onReload().catch(() => undefined);
                            }}
                        >
                            {t("retryPreview")}
                        </button>
                    </div>
                )}
                {send.status === "failed" &&
                    !(send.error instanceof UnconfirmedError) && (
                        <WriteFailure error={send.error}>
                            {send.fields.general.length > 0 &&
                                ` ${send.fields.general.join(" ")}`}
                        </WriteFailure>
                    )}
                {attempt.outstanding && (
                    <UnconfirmedNotice
                        repeatable={
                            controls.send && attempt.repeats(bodyOf(draft))
                        }
                    />
                )}
                {held && (
                    <p className="field-error" id={heldId} role="status">
                        {t("draftHeld")}
                    </p>
                )}
                <div className="button-group">
                    <button
                        className="button"
                        type="submit"
                        disabled={!controls.send}
                        aria-describedby={held ? heldId : undefined}
                    >
                        {sending ? t("sending") : t("send")}
                    </button>
                    {controls.away && (
                        <button
                            className="button secondary"
                            type="button"
                            onClick={onReturn}
                        >
                            {t("returnToDraftDay", { day: draftDay })}
                        </button>
                    )}
                    <button
                        className="button secondary"
                        type="button"
                        disabled={!controls.discard}
                        onClick={onDiscard}
                    >
                        {t("discardDraft")}
                    </button>
                </div>
            </form>
        </section>
    );
}

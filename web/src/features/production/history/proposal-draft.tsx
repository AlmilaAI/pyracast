"use client";
import { useTranslations } from "next-intl";
import { useEffect, useEffectEvent, useId, useRef } from "react";
import type { PlantScope } from "@/lib/api";
import { api } from "@/lib/api/client";
import { ApiError, UnconfirmedError } from "@/lib/api/errors";
import { unscaleDecimal } from "@/lib/format/number";
import type { Vocabulary } from "@/lib/vocabulary";
import { useFormat } from "@/lib/format/use-format";
import { serverTrim, useAttempt } from "@/lib/idempotency";
import {
    groupByLocalHour,
    revertOutcome,
    type RevertInterval,
} from "@/lib/production";
import { ControlField, UnconfirmedNotice, WriteFailure } from "@/ui/form";
import { usePlantUnits } from "@/ui/plant-units";
import { useGroupRemovalText, useRevertOutcomeText } from "@/ui/revert-outcome";
import { Notice } from "@/ui/ui";
import { useLabel } from "@/ui/vocabulary";
import {
    hourTotalMwh,
    intervalKey,
    isQuarterInterval,
    saveFailure,
    type EnergyUnit,
    type Interval,
} from "./model";
import {
    batchPreviewOutcomes,
    canStage,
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
import styles from "./proposal-draft.module.css";

type ProposalBody = {
    configuration_id: number;
    unit: EnergyUnit;
    changes: ReturnType<typeof proposalChanges>;
    reason: string;
};

export function ProposalDraft({
    scope,
    configuration,
    timezone,
    draft,
    controls,
    rows,
    intervalLabel,
    request,
    onEvent,
    onEdit,
    onRemove,
    onRemoveGroup,
    onGroupStageRevert,
    onReturn,
    onDiscard,
    onReload,
    onSent,
}: {
    scope: PlantScope;
    configuration: number;
    timezone: string;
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
    onRemoveGroup: (
        hour: Pick<Interval, "starts_at" | "ends_at">,
        keys: readonly string[],
    ) => void;
    onGroupStageRevert: (
        hour: Pick<Interval, "starts_at" | "ends_at">,
        rows: readonly Interval[],
    ) => void;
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
    const draftUnits = {
        scale: draft.unit === "kWh" ? (1000 as const) : (1 as const),
        hourly_decimals: draft.decimals,
        energy: draft.unit,
    };
    const revertText = useRevertOutcomeText(units);
    const groupRemoval = useGroupRemovalText(draftUnits);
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

    const stagedEnergyText = (
        item: Extract<StagedChange, { action: "set" }>,
    ) =>
        item.preservedEnergyMwh !== undefined
            ? format.hourlyQuantity(item.preservedEnergyMwh, draftUnits)
            : format.hourlyQuantity(item.energy, {
                  scale: 1,
                  hourly_decimals: draft.decimals,
                  energy: draft.unit,
              });
    const stagedEnergyMwh = (item: Extract<StagedChange, { action: "set" }>) =>
        item.preservedEnergyMwh !== undefined
            ? item.preservedEnergyMwh
            : draft.unit === "kWh"
              ? unscaleDecimal(item.energy, 1000)
              : item.energy;

    const hourBuckets = groupByLocalHour(items, timezone);
    type HourBounds = (typeof hourBuckets)[number]["hour"];

    const previewCoverageRefused =
        batchPreview.status === "failed" &&
        saveFailure(batchPreview.error).partialHourCoverage;
    const sendCoverageRefused =
        send.status === "failed" && saveFailure(send.error).partialHourCoverage;
    const coverageRefused = previewCoverageRefused || sendCoverageRefused;
    const stagedKeys = new Set(items.map((item) => item.key));
    type CoverageOffer =
        | {
              kind: "revert";
              hour: HourBounds;
              rows: Interval[];
          }
        | {
              kind: "set";
              hour: HourBounds;
              firstKey: string;
          };
    const coverageOffers: CoverageOffer[] = [];
    if (coverageRefused && rows && !controls.away) {
        for (const bucket of hourBuckets) {
            if (!bucket.items.some(isQuarterInterval)) continue;
            const hourRows = rows.filter((row) => {
                const startMs = Date.parse(row.starts_at);
                const endMs = Date.parse(row.ends_at);
                return (
                    startMs >= bucket.hour.startMs && endMs <= bucket.hour.endMs
                );
            });
            if (bucket.items.every((item) => item.action === "revert")) {
                const removable = hourRows.filter((row) =>
                    canStage(row, "revert"),
                );
                if (
                    removable.length >= 2 &&
                    removable.some((row) => !stagedKeys.has(intervalKey(row)))
                ) {
                    coverageOffers.push({
                        kind: "revert",
                        hour: bucket.hour,
                        rows: removable,
                    });
                }
            } else {
                const missingSettable = hourRows.filter(
                    (row) =>
                        !stagedKeys.has(intervalKey(row)) &&
                        canStage(row, "set"),
                );
                if (missingSettable.length > 0) {
                    coverageOffers.push({
                        kind: "set",
                        hour: bucket.hour,
                        firstKey: intervalKey(missingSettable[0]!),
                    });
                }
            }
        }
    }

    const renderPlainItem = (item: StagedChange, quarter: boolean) => {
        const interval = intervalLabel(item);
        const refusal = refused(item);
        const outcome =
            item.action === "revert"
                ? revertOutcome(
                      effectiveRevertFor(item, items, batchPreview, draft.unit),
                      item,
                  )
                : null;
        return (
            <li key={item.key}>
                <span>
                    <strong>{interval}</strong>{" "}
                    {item.action === "set"
                        ? `${stagedEnergyText(item)} · ${label("ObservationQuality", item.quality)}`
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
                    <span className="field-error">{refusal.message}</span>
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
                        aria-label={
                            quarter
                                ? t("takeOutOfRequestNamed", { interval })
                                : t("removeStagedInterval", { interval })
                        }
                        disabled={!controls.remove}
                        onClick={() => {
                            onRemove(item.key);
                            if (count > 1) heading.current?.focus();
                        }}
                    >
                        {quarter ? t("takeOutOfRequest") : t("removeStaged")}
                    </button>
                </span>
            </li>
        );
    };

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
                {hourBuckets.flatMap((bucket) => {
                    const hasQuarter = bucket.items.some(isQuarterInterval);
                    if (!hasQuarter)
                        return bucket.items.map((item) =>
                            renderPlainItem(item, false),
                        );
                    if (bucket.items.length === 1)
                        return [renderPlainItem(bucket.items[0]!, true)];
                    const hourLabel = intervalLabel(bucket.hour);
                    const bucketKeys = bucket.items.map((item) => item.key);
                    const takeOutButton = (
                        <button
                            className="button secondary"
                            type="button"
                            aria-label={t("takeOutOfRequestNamed", {
                                interval: hourLabel,
                            })}
                            disabled={!controls.remove}
                            onClick={() => {
                                onRemoveGroup(bucket.hour, bucketKeys);
                                if (count > bucketKeys.length)
                                    heading.current?.focus();
                            }}
                        >
                            {t("takeOutOfRequest")}
                        </button>
                    );
                    if (
                        bucket.items.every((item) => item.action === "revert")
                    ) {
                        const seen = new Map<string, RevertInterval>();
                        let allKnown = true;
                        for (const item of bucket.items) {
                            if (item.action !== "revert") continue;
                            const resolved = effectiveRevertFor(
                                item,
                                items,
                                batchPreview,
                                draft.unit,
                            );
                            if (resolved == null) {
                                allKnown = false;
                                break;
                            }
                            for (const entry of resolved.intervals) {
                                const entryKey = intervalKey(entry);
                                if (!seen.has(entryKey))
                                    seen.set(entryKey, entry);
                            }
                        }
                        const restored = [...seen.values()].sort(
                            (a, b) =>
                                Date.parse(a.starts_at) -
                                Date.parse(b.starts_at),
                        );
                        const outcome = allKnown
                            ? revertOutcome(
                                  { intervals: restored, token: "" },
                                  bucket.hour,
                              )
                            : null;
                        const anyHeld = bucket.items.some((item) =>
                            controls.held.has(item.key),
                        );
                        const anyStale = bucket.items.some((item) =>
                            controls.stale.has(item.key),
                        );
                        const groupRefusals = [
                            ...new Set(
                                bucket.items
                                    .map((item) => refused(item)?.message)
                                    .filter((text): text is string =>
                                        Boolean(text),
                                    ),
                            ),
                        ];
                        return [
                            <li className={styles.hourCard} key={bucket.key}>
                                <div className={styles.hourHeader}>
                                    <span>
                                        {groupRemoval.summary(
                                            hourLabel,
                                            bucket.items.length,
                                            outcome,
                                            intervalLabel,
                                        )}
                                    </span>
                                    {takeOutButton}
                                </div>
                                {anyStale && (
                                    <span className="field-error">
                                        {anyHeld
                                            ? t("stagedPending")
                                            : t("stagedChanged")}
                                    </span>
                                )}
                                {groupRefusals.map((message) => (
                                    <span className="field-error" key={message}>
                                        {message}
                                    </span>
                                ))}
                            </li>,
                        ];
                    }
                    const totalMwh = hourTotalMwh(
                        bucket.hour.startMs,
                        bucket.hour.endMs,
                        bucket.items.map((item) => ({
                            starts_at: item.starts_at,
                            ends_at: item.ends_at,
                            energy_mwh:
                                item.action === "set"
                                    ? stagedEnergyMwh(item)
                                    : null,
                            quality:
                                item.action === "set" ? item.quality : null,
                        })),
                    );
                    return [
                        <li className={styles.hourCard} key={bucket.key}>
                            <div className={styles.hourHeader}>
                                <span className={styles.hourTitle}>
                                    <strong>{hourLabel}</strong>
                                    {totalMwh != null && (
                                        <span className={styles.hourTotal}>
                                            {t("hourTotal")}:{" "}
                                            {format.hourlyQuantity(
                                                totalMwh,
                                                draftUnits,
                                            )}
                                        </span>
                                    )}
                                </span>
                                {takeOutButton}
                            </div>
                            <ul className={styles.quarterRows}>
                                {bucket.items.map((item) => {
                                    const interval = intervalLabel(item);
                                    const refusal = refused(item);
                                    return (
                                        <li
                                            className={styles.quarterRow}
                                            key={item.key}
                                        >
                                            <span
                                                className={styles.quarterLabel}
                                            >
                                                <span
                                                    className={
                                                        styles.quarterTime
                                                    }
                                                >
                                                    {interval}
                                                </span>
                                                <span
                                                    className={
                                                        styles.quarterValue
                                                    }
                                                >
                                                    {item.action === "set"
                                                        ? item.quality ===
                                                          "valid"
                                                            ? stagedEnergyText(
                                                                  item,
                                                              )
                                                            : `${stagedEnergyText(item)} · ${label("ObservationQuality", item.quality)}`
                                                        : history(
                                                              "remove_correction",
                                                          )}
                                                </span>
                                            </span>
                                            <button
                                                className="button secondary"
                                                type="button"
                                                aria-label={t(
                                                    "editStagedInterval",
                                                    { interval },
                                                )}
                                                disabled={
                                                    !controls.editable.has(
                                                        item.key,
                                                    )
                                                }
                                                onClick={() => onEdit(item.key)}
                                            >
                                                {t("editStaged")}
                                            </button>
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
                                        </li>
                                    );
                                })}
                            </ul>
                        </li>,
                    ];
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
                        {!previewCoverageRefused && (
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
                        )}
                    </div>
                )}
                {send.status === "failed" &&
                    !(send.error instanceof UnconfirmedError) && (
                        <WriteFailure error={send.error}>
                            {send.fields.general.length > 0 &&
                                ` ${send.fields.general.join(" ")}`}
                        </WriteFailure>
                    )}
                {coverageOffers.length > 0 && (
                    <div className={styles.coverageOffers}>
                        {coverageOffers.map((offer) => (
                            <button
                                key={intervalKey(offer.hour)}
                                className="button secondary"
                                type="button"
                                disabled={sending}
                                onClick={() =>
                                    offer.kind === "revert"
                                        ? onGroupStageRevert(
                                              offer.hour,
                                              offer.rows,
                                          )
                                        : onEdit(offer.firstKey)
                                }
                            >
                                {t("addOtherQuarters", {
                                    hour: intervalLabel(offer.hour),
                                })}
                            </button>
                        ))}
                    </div>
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

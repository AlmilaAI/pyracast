"use client";
import { useTranslations } from "next-intl";
import dynamic from "next/dynamic";
import { useCallback, useRef, useState } from "react";
import { OutageApproval } from "./outage-approval";
import { DbpNoticeNote } from "./dbp-notice";
import type { ApprovalLink } from "./loss-placement";
import type { PlantScope } from "@/lib/api";
import { DisplayError } from "@/lib/api/errors";
import { useFormat } from "@/lib/format/use-format";
import { sectionUnavailable } from "@/lib/on-demand";
import { TextAreaField, formText, type Submitted } from "@/ui/form";
import { usePlantUnits } from "@/ui/plant-units";
import { Notice } from "@/ui/ui";
import { StatusTag, useLabel } from "@/ui/vocabulary";
import { useOutageTitle } from "./outage-title";
import { isPartial } from "@/lib/outages";
import type { Outage, OutageChange, Workflow } from "./model";
import { outageCardReceipt, type OutageCardRow } from "./outage-receipt-model";
import {
    pastInstant,
    PastTimeField,
    startOfCurrentMinute,
} from "./outage-time";
import styles from "./outage-editor.module.css";
import { PartialReturnFields, partialReturn } from "./return-fields";
import {
    OutageWorkflowForm,
    type OutageFormState,
} from "./outage-workflow-form";

type Submit = (change: OutageChange) => Promise<Submitted>;

const OutageReceiptSheet = dynamic(
    () =>
        import("./outage-receipt-sheet").then(
            (module) => module.OutageReceiptSheet,
            sectionUnavailable,
        ),
    { loading: () => null },
);

function OutageReceiptLine({
    outage,
    timezone,
}: {
    outage: OutageCardRow;
    timezone: string;
}) {
    const receipt = useTranslations("OutageReceipt");
    const format = useFormat();
    const summary = outageCardReceipt(outage);
    if (summary.kind === "none") return null;
    if (summary.kind === "acknowledged") {
        return (
            <p
                className="fine outage-receipt-line"
                data-outage-receipt-status="acknowledged"
                data-revision-author={
                    summary.isRevisionAuthor ? "true" : undefined
                }
            >
                {receipt("cardSeen", {
                    name: summary.isRevisionAuthor
                        ? `${summary.name} (${receipt("revisionAuthor")})`
                        : summary.name,
                    time: format.time(summary.acknowledgedAt, timezone),
                })}
            </p>
        );
    }
    const key =
        summary.kind === "stale"
            ? "cardStale"
            : summary.kind === "pending"
              ? "cardPending"
              : "cardUnavailable";
    return (
        <p
            className="fine outage-receipt-line"
            data-outage-receipt-status={summary.kind}
        >
            {receipt(key)}
        </p>
    );
}

function OutagePeriod({
    outage,
    timezone,
}: {
    outage: Outage;
    timezone: string;
}) {
    const t = useTranslations("Outages");
    const format = useFormat();
    const label = useLabel();
    const { starts_at, status } = outage;
    const ends_at = status === "cancelled" ? null : outage.ends_at;
    const lines = [];
    // The heading of a record without a title names its kind.
    if (outage.title) lines.push(label("IncidentKind", outage.kind));
    if (ends_at) {
        const period = format.period(starts_at, ends_at, timezone);
        lines.push(
            outage.ended_from_production
                ? t("endedFromProduction", { period })
                : period,
        );
    } else {
        lines.push(t("startLine", { time: format.time(starts_at, timezone) }));
    }
    return <p>{lines.join(" · ")}</p>;
}

function OutageEffect({ outage }: { outage: Outage }) {
    const t = useTranslations("Outages");
    const format = useFormat();
    const label = useLabel();
    const units = usePlantUnits();
    if (outage.effect === "stations_out")
        return (
            <p>
                {t("stationsLine", {
                    numbers: outage.stations_out.join(", "),
                })}
            </p>
        );
    if (outage.effect === "grid_limit")
        return (
            <p>
                {outage.grid_limit_mw === 0
                    ? t("noExport")
                    : t("gridValue", {
                          power: format.recordedQuantityScaled(
                              outage.grid_limit_mw,
                              units.ac_power,
                              units.scale,
                          ),
                      })}
            </p>
        );
    if (outage.effect === "reduced_capacity" && outage.available_dc_mw != null)
        return (
            <p>
                {t("availablePanels", {
                    value: format.recordedScaled(
                        outage.available_dc_mw,
                        units.scale,
                    ),
                    unit: units.dc_power,
                })}
            </p>
        );
    return (
        <p>
            {outage.planned &&
            Date.parse(outage.created_at) < Date.parse(outage.starts_at)
                ? t("plannedFullOutage")
                : label("OutageEffect", outage.effect)}
        </p>
    );
}

function PriceCallLine({
    call: {
        lowest_price: lowest,
        highest_price: highest,
        learned_limit: limit,
    },
}: {
    call: NonNullable<OutageCardRow["price_call"]>;
}) {
    const t = useTranslations("PriceStops");
    const format = useFormat();
    const prices = [...new Set([lowest, highest])].map((price) =>
        format.recorded(price),
    );
    return (
        <span className="fine">
            {t("price", { prices: prices.join("\u2013") })} · {t("automatic")}
            {limit !== null &&
                ` · ${t("learnedLimit", { limit: format.recorded(limit) })}`}
        </span>
    );
}

function LossRecord({
    outage,
    timezone,
}: {
    outage: OutageCardRow;
    timezone: string;
}) {
    const t = useTranslations("OpenLosses");
    const format = useFormat();
    const { open_loss_recorded_by: name, open_loss_confirmed_on: confirmed } =
        outage;
    if (!name) return null;
    const recorded = t("recordedBy", {
        name,
        day: format.date(outage.created_at, timezone),
    });
    return (
        <p className="fine">
            {confirmed
                ? `${recorded} · ${t("lastConfirmed", { day: format.day(confirmed) })}`
                : recorded}
        </p>
    );
}

export function OutageCard({
    outage,
    scope,
    tenantId,
    pendingLink,
    showResolveAction,
    onLossSlot,
    resolveLabel,
    offered,
    configurationChanged,
    workflow,
    onOpen,
    onClose,
    onDiscard,
    onSubmit,
    onReload,
    ...form
}: OutageFormState & {
    outage: OutageCardRow;
    scope: PlantScope;
    tenantId: number;
    pendingLink: ApprovalLink | null;
    showResolveAction: boolean;
    onLossSlot?: (id: number, node: HTMLDivElement | null) => void;
    resolveLabel: string;
    // Whether this card offers its proposal controls; they act only while nothing on the screen is being sent.
    offered: boolean;
    configurationChanged: boolean;
    // The screen's open resolution or cancellation when it belongs to this outage.
    workflow: Workflow | null;
    onOpen: (kind: "update" | "resolve" | "cancel") => void;
    onClose: () => void;
    onDiscard: () => void;
    onSubmit: Submit;
    onReload: () => void;
}) {
    const { timezone, controls } = form;
    const t = useTranslations("Outages");
    const receipt = useTranslations("OutageReceipt");
    const format = useFormat();
    const called = outage.price_call;
    const name = useOutageTitle()(outage);
    // A row of the folded price stops, which name it, is told apart by its hours.
    const title =
        called && outage.ends_at
            ? format.period(outage.starts_at, outage.ends_at, timezone)
            : name;
    const receiptTriggerRef = useRef<HTMLButtonElement>(null);
    const [receiptOpen, setReceiptOpen] = useState(false);
    const lossSlotRef = useCallback(
        (node: HTMLDivElement | null) => {
            onLossSlot?.(outage.id, node);
        },
        [onLossSlot, outage.id],
    );
    const resolving = workflow?.kind === "resolve" ? workflow : null;
    const cancelling = workflow?.kind === "cancel" ? workflow : null;
    const details = (
        <>
            {outage.notes && <p>{outage.notes}</p>}
            <LossRecord outage={outage} timezone={timezone} />
            {outage.dbp_notice && <DbpNoticeNote outage={outage} />}
            {configurationChanged && (
                <Notice>{t("configurationChanged")}</Notice>
            )}
            {onLossSlot && <div className={styles.loss} ref={lossSlotRef} />}
            {pendingLink && (
                <OutageApproval
                    tenantId={tenantId}
                    link={pendingLink}
                    title={title}
                />
            )}
            {(offered || outage.status !== "cancelled") && (
                <div className="button-group">
                    {outage.status !== "cancelled" && !called && (
                        <button
                            ref={receiptTriggerRef}
                            type="button"
                            className="button secondary"
                            data-opens="receipt"
                            data-outage={outage.id}
                            onClick={() => setReceiptOpen(true)}
                        >
                            {receipt("openSheet")}
                        </button>
                    )}
                    {offered && (
                        <button
                            className="button secondary"
                            data-opens="update"
                            data-outage={outage.id}
                            disabled={!controls.acts}
                            onClick={() => onOpen("update")}
                        >
                            {t("editReport")}
                        </button>
                    )}
                    {offered && showResolveAction && (
                        <button
                            className="button secondary"
                            data-opens="resolve"
                            data-outage={outage.id}
                            disabled={!controls.acts}
                            onClick={() => onOpen("resolve")}
                        >
                            {resolveLabel}
                        </button>
                    )}
                </div>
            )}
            {receiptOpen && (
                <OutageReceiptSheet
                    outage={outage}
                    title={title}
                    scope={scope}
                    timezone={timezone}
                    onReload={onReload}
                    onClose={() => {
                        setReceiptOpen(false);
                        receiptTriggerRef.current?.focus();
                    }}
                />
            )}
            {resolving && (
                <ResolveOutageForm
                    workflow={resolving}
                    {...form}
                    onSubmit={onSubmit}
                    onClose={onClose}
                />
            )}
            {(offered || cancelling) && (
                <details open={!!cancelling}>
                    {/* The screen decides whether the cancellation is open, so the summary asks it instead of toggling. */}
                    <summary
                        data-opens="cancel"
                        data-outage={outage.id}
                        aria-disabled={!controls.acts || undefined}
                        onClick={(event) => {
                            event.preventDefault();
                            if (cancelling) {
                                if (controls.close) onClose();
                            } else if (controls.acts) onOpen("cancel");
                        }}
                    >
                        {t(
                            outage.status === "planned"
                                ? "cancelPlan"
                                : "cancelOutage",
                        )}
                    </summary>
                    {cancelling && (
                        <CancelOutageForm
                            key={cancelling.form}
                            workflow={cancelling}
                            {...form}
                            onSubmit={onSubmit}
                            onClose={onClose}
                            onDiscard={onDiscard}
                        />
                    )}
                </details>
            )}
        </>
    );
    if (called) {
        const line = (
            <>
                <strong>{title}</strong> <PriceCallLine call={called} />
            </>
        );
        return (
            <article id={`outage-${outage.id}`} tabIndex={-1}>
                {offered || cancelling || pendingLink ? (
                    <details>
                        <summary>{line}</summary>
                        {details}
                    </details>
                ) : (
                    <p>{line}</p>
                )}
            </article>
        );
    }
    return (
        <article
            className="provenance"
            id={`outage-${outage.id}`}
            tabIndex={-1}
        >
            <div className="section-heading">
                <h3
                    tabIndex={-1}
                    data-outage={outage.id}
                    data-fragment-target=""
                >
                    {title}
                </h3>
                <StatusTag group="IncidentStatus" value={outage.status} />
            </div>
            <OutageReceiptLine outage={outage} timezone={timezone} />
            <OutagePeriod outage={outage} timezone={timezone} />
            <OutageEffect outage={outage} />
            {details}
        </article>
    );
}

type FormProps = OutageFormState & {
    workflow: Workflow & { outage: Outage };
    onSubmit: Submit;
};

function ResolveOutageForm({
    workflow: { outage, stale },
    onSubmit,
    onClose,
    ...form
}: FormProps & { onClose: () => void }) {
    const t = useTranslations("Outages");
    const losses = useTranslations("OpenLosses");
    const [openedAt] = useState(startOfCurrentMinute);
    const { timezone, direct } = form;
    const { scale } = usePlantUnits();
    const partial = isPartial(outage.effect);
    const changeOf = (data: FormData): OutageChange => {
        if (partial)
            return partialReturn(data, outage, timezone, scale, losses, t);
        const ends = pastInstant(data, timezone, t);
        if (!ends) throw new DisplayError(t("chooseEndTime"));
        if (Date.parse(ends) <= Date.parse(outage.starts_at))
            throw new DisplayError(t("resolutionAfterStart"));
        return {
            action: "resolve",
            outage,
            ends_at: ends,
        };
    };
    return (
        <OutageWorkflowForm
            {...form}
            stale={stale}
            saveLabel={t("save")}
            dateField='input[name="ends_at"]'
            changeOf={changeOf}
            onSubmit={(data) => onSubmit(changeOf(data))}
            onDiscard={onClose}
            close={{ label: t("closeForm"), onClose }}
        >
            {partial ? (
                <PartialReturnFields
                    outage={outage}
                    direct={direct}
                    timezone={timezone}
                />
            ) : (
                <PastTimeField
                    label={t("resolvedAt")}
                    timezone={timezone}
                    filledFrom={openedAt}
                    after={outage.starts_at}
                />
            )}
        </OutageWorkflowForm>
    );
}

function CancelOutageForm({
    workflow: { outage, stale },
    onSubmit,
    onClose,
    onDiscard,
    ...form
}: FormProps & { onClose: () => void; onDiscard: () => void }) {
    const t = useTranslations("Outages");
    const proposals = useTranslations("ChangeRequests");
    const planned = outage.status === "planned";
    const changeOf = (data: FormData): OutageChange => ({
        action: "cancel",
        outage,
        reason: formText(data, "reason"),
    });
    return (
        <OutageWorkflowForm
            {...form}
            stale={stale}
            saveLabel={t(planned ? "cancelPlan" : "cancelOutage")}
            changeOf={changeOf}
            onSubmit={(data) => onSubmit(changeOf(data))}
            onDiscard={onDiscard}
            close={{ label: t("closeForm"), onClose }}
        >
            {!form.direct && !planned && (
                <TextAreaField
                    label={proposals("optionalReason")}
                    name="reason"
                    maxLength={500}
                />
            )}
        </OutageWorkflowForm>
    );
}

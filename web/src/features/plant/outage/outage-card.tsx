"use client";
import { useTranslations } from "next-intl";
import { useCallback, useState } from "react";
import { OutageApproval } from "./outage-approval";
import { DbpNoticeNote } from "./dbp-notice";
import type { ApprovalLink } from "./loss-placement";
import { DisplayError } from "@/lib/api/errors";
import { useFormat } from "@/lib/format/use-format";
import { TextAreaField, formText, type Submitted } from "@/ui/form";
import { usePlantUnits } from "@/ui/plant-units";
import { Notice } from "@/ui/ui";
import { StatusTag, useLabel } from "@/ui/vocabulary";
import { useOutageTitle } from "./outage-title";
import { endsAhead, plannedDays } from "@/lib/outage-days";
import { isPartial } from "@/lib/outages";
import type { Outage, OutageChange, OutageRow, Workflow } from "./model";
import {
    OutageTimeField,
    plantInstant,
    startOfCurrentMinute,
} from "./outage-time";
import styles from "./outage-editor.module.css";
import {
    RETURN_DAY_FIELD,
    PartialReturnFields,
    partialReturn,
} from "./return-fields";
import {
    OutageWorkflowForm,
    type OutageFormState,
} from "./outage-workflow-form";

type Submit = (change: OutageChange) => Promise<Submitted>;

// A partial record covers whole plant days, so it reads as days; the others keep their start and end times.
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
    if (status !== "cancelled" && endsAhead(outage, timezone)) {
        const { first, last } = plannedDays(outage, timezone);
        lines.push(t("firstDayLine", { day: format.day(first) }));
        lines.push(t("lastDayLine", { day: format.day(last) }));
    } else if (isPartial(outage.effect)) {
        const day = format.date(starts_at, timezone);
        lines.push(
            t(status === "active" ? "sinceLine" : "startedOnLine", { day }),
        );
        if (ends_at)
            lines.push(
                t("backInServiceLine", { day: format.date(ends_at, timezone) }),
            );
    } else if (ends_at) {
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

function LossRecord({
    outage,
    timezone,
}: {
    outage: OutageRow;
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
    ...form
}: OutageFormState & {
    outage: OutageRow;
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
}) {
    const { timezone, controls } = form;
    const t = useTranslations("Outages");
    const format = useFormat();
    const title = useOutageTitle()(outage);
    const lossSlotRef = useCallback(
        (node: HTMLDivElement | null) => {
            onLossSlot?.(outage.id, node);
        },
        [onLossSlot, outage.id],
    );
    const resolving = workflow?.kind === "resolve" ? workflow : null;
    const cancelling = workflow?.kind === "cancel" ? workflow : null;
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
            <OutagePeriod outage={outage} timezone={timezone} />
            <OutageEffect outage={outage} />
            {outage.status === "active" &&
                isPartial(outage.effect) &&
                outage.expected_return_on && (
                    <p>
                        {t("expectedBackOnLine", {
                            day: format.day(outage.expected_return_on),
                        })}
                    </p>
                )}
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
            {offered && (
                <div className="button-group">
                    <button
                        className="button secondary"
                        data-opens="update"
                        data-outage={outage.id}
                        disabled={!controls.acts}
                        onClick={() => onOpen("update")}
                    >
                        {t("editReport")}
                    </button>
                    {showResolveAction && (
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
    const partial = isPartial(outage.effect);
    const changeOf = (data: FormData): OutageChange => {
        if (partial) return partialReturn(data, outage, timezone, losses);
        const ends = plantInstant(data, "ends_at", timezone, t);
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
            dateField={partial ? RETURN_DAY_FIELD : 'input[name="ends_at"]'}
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
                <OutageTimeField
                    label={t("resolvedAt")}
                    name="ends_at"
                    timezone={timezone}
                    filledFrom={openedAt}
                    required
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

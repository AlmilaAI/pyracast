"use client";
import { useTranslations } from "next-intl";
import { useCallback, useRef, useState } from "react";
import { OutageApproval } from "./outage-approval";
import type { ApprovalLink } from "./loss-placement";
import { DisplayError } from "@/lib/api/errors";
import { toPlantInput } from "@/lib/format/time";
import { useFormat } from "@/lib/format/use-format";
import { CheckboxField, formText, type Submitted } from "@/ui/form";
import { usePlantUnits } from "@/ui/plant-units";
import { Notice } from "@/ui/ui";
import { StatusTag, useLabel } from "@/ui/vocabulary";
import { useOutageTitle } from "./outage-title";
import { dayAfter, plantMidnight } from "@/lib/outage-days";
import { isPartial } from "@/lib/outages";
import type { Outage, OutageChange, Workflow } from "./model";
import { OutageDayField } from "./outage-editor";
import {
    OutageTimeField,
    plantInstant,
    startOfCurrentMinute,
} from "./outage-time";
import styles from "./outage-editor.module.css";
import {
    OutageWorkflowForm,
    useHeldFocus,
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
    const kind = label("IncidentKind", outage.kind);
    const partial = isPartial(outage.effect);
    const time = (value: string) =>
        partial ? format.date(value, timezone) : format.time(value, timezone);
    return (
        <p>
            {partial
                ? t("firstDayLine", { kind, day: time(outage.starts_at) })
                : outage.title
                  ? t("started", { kind, time: time(outage.starts_at) })
                  : t("startLine", { time: time(outage.starts_at) })}
            {outage.status !== "cancelled" && outage.ends_at
                ? partial
                    ? t("backInServiceLine", { day: time(outage.ends_at) })
                    : t(
                          outage.ended_from_production
                              ? "resolvedFromProduction"
                              : "resolved",
                          { time: time(outage.ends_at) },
                      )
                : null}
        </p>
    );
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
            {outage.planned
                ? t("plannedFullOutage")
                : label("OutageEffect", outage.effect)}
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
    outage: Outage;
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
    const { timezone, direct, controls, hold } = form;
    const t = useTranslations("Outages");
    const proposals = useTranslations("ChangeRequests");
    const format = useFormat();
    const title = useOutageTitle()(outage);
    const cancellation = useRef<HTMLDetailsElement>(null);
    const summary = useRef<HTMLElement>(null);
    const lossSlotRef = useCallback(
        (node: HTMLDivElement | null) => {
            onLossSlot?.(outage.id, node);
        },
        [onLossSlot, outage.id],
    );
    const resolving = workflow?.kind === "resolve" ? workflow : null;
    const cancelling = workflow?.kind === "cancel" ? workflow : null;
    useHeldFocus(cancelling && hold, cancellation, summary);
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
                        {direct ? t("editReport") : proposals("proposeUpdate")}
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
                <details ref={cancellation} open={!!cancelling}>
                    {/* The screen decides whether the cancellation is open, so the summary asks it instead of toggling. */}
                    <summary
                        ref={summary}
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
                        {outage.status === "planned"
                            ? t(direct ? "cancelPlan" : "proposePlanCancel")
                            : direct
                              ? t("cancelAnIncorrectEntry")
                              : proposals("proposeCancellation")}
                    </summary>
                    {cancelling && (
                        <CancelOutageForm
                            key={cancelling.form}
                            workflow={cancelling}
                            {...form}
                            onSubmit={onSubmit}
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
    const [openedAt] = useState(startOfCurrentMinute);
    const { timezone } = form;
    const partial = isPartial(outage.effect);
    const changeOf = (data: FormData): OutageChange => {
        const ends = partial
            ? plantMidnight(data, "ends_at", timezone, t)
            : plantInstant(data, "ends_at", timezone, t);
        if (!ends)
            throw new DisplayError(
                t(partial ? "chooseBackDay" : "chooseEndTime"),
            );
        if (Date.parse(ends) <= Date.parse(outage.starts_at))
            throw new DisplayError(
                t(partial ? "backAfterFirstDay" : "resolutionAfterStart"),
            );
        return {
            action: "resolve",
            outage,
            ends_at: ends,
            reason: formText(data, "reason"),
        };
    };
    return (
        <OutageWorkflowForm
            {...form}
            stale={stale}
            saveLabel={t("saveResolution")}
            dismissFocus='input[name="ends_at"]'
            changeOf={changeOf}
            onSubmit={(data) => onSubmit(changeOf(data))}
            onDiscard={onClose}
            close={{ label: t("closeForm"), onClose }}
        >
            {partial ? (
                <OutageDayField
                    label={t("backInService")}
                    name="ends_at"
                    timezone={timezone}
                    filledFrom={openedAt}
                    min={dayAfter(
                        toPlantInput(outage.starts_at, timezone).slice(0, 10),
                    )}
                    required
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
    onDiscard,
    ...form
}: FormProps & { onDiscard: () => void }) {
    const t = useTranslations("Outages");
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
            dismissFocus="input, textarea, button"
            changeOf={changeOf}
            onSubmit={(data) => onSubmit(changeOf(data))}
            onDiscard={onDiscard}
        >
            {!planned && (
                <CheckboxField label={t("confirmationIncorrect")} required />
            )}
        </OutageWorkflowForm>
    );
}

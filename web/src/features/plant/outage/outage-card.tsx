"use client";
import { useTranslations } from "next-intl";
import { useCallback, useRef, useState } from "react";
import { OutageApproval } from "./outage-approval";
import type { ApprovalLink } from "./loss-placement";
import { DisplayError } from "@/lib/api/errors";
import { toPlantInput } from "@/lib/format/time";
import { useFormat } from "@/lib/format/use-format";
import { ActionForm, CheckboxField, formText, type Submitted } from "@/ui/form";
import { usePlantUnits } from "@/ui/plant-units";
import { Notice } from "@/ui/ui";
import { StatusTag, useLabel } from "@/ui/vocabulary";
import { useOutageTitle } from "./outage-title";
import { dayAfter, plantMidnight } from "@/lib/outage-days";
import { ProposalReason } from "./proposal-reason";
import { isPartial } from "@/lib/outages";
import {
    LargeUpdateConfirmNotice,
    type LargeUpdateConfirmation,
} from "@/ui/forecast-update-feedback";
import type { Outage, OutageChange, OutageControls, Workflow } from "./model";
import {
    OutageDayField,
    repeatsWith,
    useHeldFocus,
    type Repeats,
} from "./outage-editor";
import {
    OutageTimeField,
    plantInstant,
    startOfCurrentMinute,
} from "./outage-time";
import styles from "./outage-editor.module.css";
import { StaleChanges } from "./stale-changes";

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
    timezone,
    direct,
    offered,
    controls,
    hold,
    configurationChanged,
    workflow,
    largeConfirm,
    onConfirmLarge,
    onDismissConfirm,
    onFormEdit,
    onOpen,
    onClose,
    onDiscard,
    onSubmit,
    attempt,
}: {
    outage: Outage;
    tenantId: number;
    pendingLink: ApprovalLink | null;
    showResolveAction: boolean;
    onLossSlot?: (id: number, node: HTMLDivElement | null) => void;
    resolveLabel: string;
    timezone: string;
    direct: boolean;
    // Whether this card offers its proposal controls; they act only while nothing on the screen is being sent.
    offered: boolean;
    controls: OutageControls;
    hold: string | null;
    configurationChanged: boolean;
    // The screen's open resolution or cancellation when it belongs to this outage.
    workflow: Workflow | null;
    largeConfirm?: LargeUpdateConfirmation | null;
    onConfirmLarge?: () => void;
    onDismissConfirm?: () => void;
    onFormEdit?: () => void;
    onOpen: (kind: "update" | "resolve" | "cancel") => void;
    onClose: () => void;
    onDiscard: () => void;
    onSubmit: Submit;
    attempt: Repeats | null | undefined;
}) {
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
                    timezone={timezone}
                    direct={direct}
                    controls={controls}
                    hold={hold}
                    largeConfirm={largeConfirm}
                    onConfirmLarge={onConfirmLarge}
                    onDismissConfirm={onDismissConfirm}
                    onFormEdit={onFormEdit}
                    onSubmit={onSubmit}
                    attempt={attempt}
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
                            timezone={timezone}
                            direct={direct}
                            controls={controls}
                            hold={hold}
                            largeConfirm={largeConfirm}
                            onConfirmLarge={onConfirmLarge}
                            onDismissConfirm={onDismissConfirm}
                            onFormEdit={onFormEdit}
                            onSubmit={onSubmit}
                            attempt={attempt}
                            onDiscard={onDiscard}
                        />
                    )}
                </details>
            )}
        </article>
    );
}

type FormProps = {
    workflow: Workflow & { outage: Outage };
    timezone: string;
    direct: boolean;
    controls: OutageControls;
    hold: string | null;
    largeConfirm?: LargeUpdateConfirmation | null;
    onConfirmLarge?: () => void;
    onDismissConfirm?: () => void;
    onFormEdit?: () => void;
    onSubmit: Submit;
    attempt: Repeats | null | undefined;
};

function ResolveOutageForm({
    workflow,
    timezone,
    direct,
    controls,
    hold,
    largeConfirm,
    onConfirmLarge,
    onDismissConfirm,
    onFormEdit,
    onSubmit,
    attempt,
    onClose,
}: FormProps & { onClose: () => void }) {
    const t = useTranslations("Outages");
    const proposals = useTranslations("ChangeRequests");
    const [openedAt] = useState(startOfCurrentMinute);
    const container = useRef<HTMLDivElement>(null);
    const closeButton = useRef<HTMLButtonElement>(null);
    useHeldFocus(hold, container, closeButton);
    const { outage, stale } = workflow;
    const partial = isPartial(outage.effect);
    const submitLabel = direct ? t("saveResolution") : proposals("send");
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
    const closeAction = (
        <button
            ref={closeButton}
            className="button secondary"
            type="button"
            disabled={!controls.close}
            onClick={onClose}
        >
            {t("closeForm")}
        </button>
    );
    return (
        <div ref={container}>
            {stale && (
                <StaleChanges
                    stale={stale}
                    controls={controls}
                    timezone={timezone}
                    onDiscard={onClose}
                />
            )}
            {hold && <Notice>{hold}</Notice>}
            {largeConfirm && onConfirmLarge && onDismissConfirm && (
                <LargeUpdateConfirmNotice
                    impact={largeConfirm}
                    direct={direct}
                    submitLabel={submitLabel}
                    pending={!!controls.pending}
                    onConfirm={onConfirmLarge}
                    onEditDate={() => {
                        onDismissConfirm();
                        const input =
                            container.current?.querySelector<HTMLElement>(
                                'input[name="ends_at"]',
                            );
                        input?.focus();
                    }}
                />
            )}
            <ActionForm
                permitted={controls.editable}
                pending={controls.pending}
                success={null}
                variant={largeConfirm ? "secondary" : "primary"}
                submitDisabled={Boolean(largeConfirm)}
                submit={submitLabel}
                attempt={attempt && { repeats: repeatsWith(attempt, changeOf) }}
                onEdit={() => onFormEdit?.()}
                onSubmit={(data) => onSubmit(changeOf(data))}
                actions={closeAction}
            >
                {partial ? (
                    <OutageDayField
                        label={t("backInService")}
                        name="ends_at"
                        timezone={timezone}
                        filledFrom={openedAt}
                        min={dayAfter(
                            toPlantInput(outage.starts_at, timezone).slice(
                                0,
                                10,
                            ),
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
                {!direct && <ProposalReason />}
            </ActionForm>
            {!controls.editable && (
                <div className="button-group">{closeAction}</div>
            )}
        </div>
    );
}

function CancelOutageForm({
    workflow,
    timezone,
    direct,
    controls,
    hold,
    largeConfirm,
    onConfirmLarge,
    onDismissConfirm,
    onFormEdit,
    onSubmit,
    attempt,
    onDiscard,
}: FormProps & { onDiscard: () => void }) {
    const t = useTranslations("Outages");
    const proposals = useTranslations("ChangeRequests");
    const container = useRef<HTMLDivElement>(null);
    const { outage, stale } = workflow;
    const planned = outage.status === "planned";
    const submitLabel = direct
        ? t(planned ? "cancelPlan" : "cancelOutage")
        : proposals("send");
    const changeOf = (data: FormData): OutageChange => ({
        action: "cancel",
        outage,
        reason: formText(data, "reason"),
    });
    return (
        <div ref={container}>
            {stale && (
                <StaleChanges
                    stale={stale}
                    controls={controls}
                    timezone={timezone}
                    onDiscard={onDiscard}
                />
            )}
            {hold && <Notice>{hold}</Notice>}
            {largeConfirm && onConfirmLarge && onDismissConfirm && (
                <LargeUpdateConfirmNotice
                    impact={largeConfirm}
                    direct={direct}
                    submitLabel={submitLabel}
                    pending={!!controls.pending}
                    onConfirm={onConfirmLarge}
                    onEditDate={() => {
                        onDismissConfirm();
                        container.current
                            ?.querySelector<HTMLElement>(
                                "input, textarea, button",
                            )
                            ?.focus();
                    }}
                />
            )}
            <ActionForm
                permitted={controls.editable}
                pending={controls.pending}
                success={null}
                variant={largeConfirm ? "secondary" : "primary"}
                submitDisabled={Boolean(largeConfirm)}
                submit={submitLabel}
                attempt={attempt && { repeats: repeatsWith(attempt, changeOf) }}
                onEdit={() => onFormEdit?.()}
                onSubmit={(data) => onSubmit(changeOf(data))}
            >
                {!planned && (
                    <CheckboxField
                        label={t("confirmationIncorrect")}
                        required
                    />
                )}
                {!direct && <ProposalReason />}
            </ActionForm>
        </div>
    );
}

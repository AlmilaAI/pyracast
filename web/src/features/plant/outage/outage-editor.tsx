"use client";
import { useTranslations } from "next-intl";
import { useEffect, useId, useRef, useState, type RefObject } from "react";
import { DisplayError } from "@/lib/api/errors";
import { fromPlantInput, instant, toPlantInput } from "@/lib/format/time";
import { useFormat } from "@/lib/format/use-format";
import { serverTrim } from "@/lib/idempotency";
import type { components } from "@/lib/schema";
import {
    ActionForm,
    Field,
    Select,
    TextAreaField,
    formText,
    type Submitted,
} from "@/ui/form";
import { Notice } from "@/ui/ui";
import { useLabel } from "@/ui/vocabulary";
import {
    capacityImpact,
    type Outage,
    type OutageChange,
    type OutageControls,
    type Stale,
} from "./model";
import { StaleChanges } from "./stale-changes";
import { capacityOn, type CapacityRow } from "../workspace/capacity-rows";

export type Ceilings = {
    rows: CapacityRow[];
    inverter_capacity_mw?: number | null;
};

const INCIDENT_KINDS = [
    "inverter",
    "panels",
    "grid",
    "other",
    "multiple",
] as const satisfies readonly components["schemas"]["IncidentKindEnum"][];

const IMPACTS = ["total", "reduced", "unknown"] as const;

type Translate = ReturnType<typeof useTranslations<"Outages">>;
type OutageTimeName = "starts_at" | "ends_at";

export function startOfCurrentMinute(): number {
    const millisecondsPerMinute = 60_000;
    return (
        Math.floor(Date.now() / millisecondsPerMinute) * millisecondsPerMinute
    );
}

function originalInstantName(name: OutageTimeName) {
    return `${name}_original_instant`;
}

export function OutageTimeField({
    label,
    name,
    timezone,
    filledFrom,
    required,
    onEdit,
}: {
    label: string;
    name: OutageTimeName;
    timezone: string;
    filledFrom: string | number | null | undefined;
    required?: boolean;
    onEdit?: (value: string) => void;
}) {
    const [original] = useState(() => instant(filledFrom)?.toISOString() ?? "");
    return (
        <>
            <Field
                label={label}
                name={name}
                type="datetime-local"
                defaultValue={toPlantInput(original, timezone)}
                required={required}
                onChange={
                    onEdit && ((event) => onEdit(event.currentTarget.value))
                }
            />
            <input
                type="hidden"
                name={originalInstantName(name)}
                defaultValue={original}
            />
        </>
    );
}

export function plantInstant(
    data: FormData,
    name: OutageTimeName,
    timezone: string,
    t: Translate,
): string | null {
    const value = formText(data, name);
    if (!value) return null;
    const original = formText(data, originalInstantName(name));
    const instant =
        value === toPlantInput(original, timezone)
            ? original
            : fromPlantInput(value, timezone);
    if (!instant) throw new DisplayError(t("nonexistentTime"));
    if (Date.parse(instant) > Date.now())
        throw new DisplayError(t("invalidTime"));
    return instant;
}

export type Repeats = (change: OutageChange) => boolean;

export function repeatsWith(
    repeats: Repeats,
    changeOf: (data: FormData) => OutageChange,
) {
    return (data: FormData) => {
        try {
            return repeats(changeOf(data));
        } catch {
            return false;
        }
    };
}

export function ProposalReason() {
    const t = useTranslations("ChangeRequests");
    return (
        <TextAreaField
            label={t("optionalReason")}
            name="reason"
            maxLength={500}
        />
    );
}

// A held form is disabled, so a focus inside it, or one lost with a control it disabled, moves to the one control left.
export function useHeldFocus(
    hold: string | null,
    container: RefObject<HTMLElement | null>,
    control: RefObject<HTMLElement | null>,
) {
    useEffect(() => {
        const active = document.activeElement;
        if (
            hold &&
            (active === document.body || container.current?.contains(active))
        )
            control.current?.focus();
    }, [hold, container, control]);
}

export function outageValues(
    data: FormData,
    timezone: string,
    t: Translate,
): components["schemas"]["IncidentInput"] {
    const starts = plantInstant(data, "starts_at", timezone, t);
    const ends = plantInstant(data, "ends_at", timezone, t);
    if (!starts) throw new DisplayError(t("enterTheOutageStart"));
    if (ends && Date.parse(ends) <= Date.parse(starts))
        throw new DisplayError(t("resolutionAfterStart"));
    const kind = INCIDENT_KINDS.find((value) => value === data.get("kind"));
    if (!kind) throw new DisplayError(t("chooseAValidOutageType"));
    const impact = data.get("capacity_impact");
    const capacity = (key: string) =>
        impact === "total"
            ? 0
            : impact === "unknown" || formText(data, key).trim() === ""
              ? null
              : Number(data.get(key));
    const capacities = {
        available_dc_mw: capacity("available_dc_mw"),
        available_inverter_mw: capacity("available_inverter_mw"),
        available_export_mw: capacity("available_export_mw"),
    };
    if (
        impact === "reduced" &&
        Object.values(capacities).every((value) => value === null)
    )
        throw new DisplayError(t("capacityRequired"));
    return {
        kind,
        title: serverTrim(formText(data, "title")),
        notes: serverTrim(formText(data, "notes")),
        starts_at: starts,
        ends_at: ends,
        ...capacities,
    };
}

export function OutageFields({
    outage,
    candidate,
    timezone,
    ceilings,
}: {
    outage?: Outage;
    candidate?: { starts_at: string; ends_at: string | null; title: string };
    timezone: string;
    ceilings?: Ceilings;
}) {
    const t = useTranslations("Outages");
    const format = useFormat();
    const label = useLabel();
    const [impact, setImpact] = useState(
        candidate ? "unknown" : capacityImpact(outage),
    );
    const blankHelp = useId();
    const [openedAt] = useState(startOfCurrentMinute);
    const initialStart = outage?.starts_at ?? candidate?.starts_at ?? openedAt;
    const [startDay, setStartDay] = useState(() =>
        toPlantInput(initialStart, timezone).slice(0, 10),
    );
    const capacity =
        startDay && ceilings
            ? (capacityOn(ceilings.rows, startDay) ?? ceilings.rows.at(-1))
            : undefined;
    const ceiling = (value?: number | null) =>
        value == null
            ? undefined
            : t("capacityCeiling", { value: format.recorded(value) });
    return (
        <>
            <div className="form-grid">
                <Select
                    label={t("outageType")}
                    name="kind"
                    defaultValue={
                        outage?.kind ?? (candidate ? "other" : "inverter")
                    }
                    required
                >
                    {INCIDENT_KINDS.map((kind) => (
                        <option key={kind} value={kind}>
                            {label("IncidentKind", kind)}
                        </option>
                    ))}
                </Select>
                <Field
                    label={t("incidentTitle")}
                    name="title"
                    defaultValue={outage?.title ?? candidate?.title}
                    required
                />
                <OutageTimeField
                    label={t("startedAt")}
                    name="starts_at"
                    timezone={timezone}
                    filledFrom={initialStart}
                    onEdit={(value) => setStartDay(value.slice(0, 10))}
                    required
                />
                <OutageTimeField
                    label={t("resolvedAtOptional")}
                    name="ends_at"
                    timezone={timezone}
                    filledFrom={outage?.ends_at ?? candidate?.ends_at}
                />
            </div>
            <Select
                label={t("capacityImpact")}
                name="capacity_impact"
                value={impact}
                onChange={(event) =>
                    setImpact(
                        IMPACTS.find((value) => value === event.target.value) ??
                            "total",
                    )
                }
            >
                <option value="total">{t("totalOutage")}</option>
                <option value="reduced">{t("reducedCapacity")}</option>
                <option value="unknown">{t("unknownImpact")}</option>
            </Select>
            {impact === "reduced" && (
                <>
                    <div
                        className="form-grid"
                        role="group"
                        aria-label={t("reducedCapacity")}
                        aria-describedby={blankHelp}
                    >
                        {(
                            [
                                {
                                    name: "available_dc_mw",
                                    label: t("availablePanelDCCapacityMW"),
                                    max: capacity?.dc_capacity_mw,
                                },
                                {
                                    name: "available_inverter_mw",
                                    label: t("availableInverterACCapacityMW"),
                                    max: ceilings?.inverter_capacity_mw,
                                },
                                {
                                    name: "available_export_mw",
                                    label: t("availableGridExportCapacityMW"),
                                    max: capacity?.export_limit_mw,
                                },
                            ] as const
                        ).map(({ name, label, max }) => (
                            <Field
                                key={name}
                                label={label}
                                name={name}
                                type="number"
                                min={0}
                                max={max ?? undefined}
                                hint={ceiling(max)}
                                step="any"
                                defaultValue={outage?.[name] ?? ""}
                            />
                        ))}
                    </div>
                    <p id={blankHelp} className="fine">
                        {t("remainingCapacityHelp")}
                    </p>
                </>
            )}
            {!candidate && (
                <>
                    <p className="fine">{t("reportingHelp")}</p>
                    <p className="fine">{t("editingHelp")}</p>
                </>
            )}
            <TextAreaField
                label={t("notesOptional")}
                name="notes"
                defaultValue={outage?.notes}
            />
        </>
    );
}

export function OutageEditor({
    outage,
    stale,
    timezone,
    ceilings,
    direct,
    controls,
    hold,
    onSubmit,
    attempt,
    onClose,
}: {
    outage?: Outage;
    stale: Stale | null;
    timezone: string;
    ceilings?: Ceilings;
    direct: boolean;
    controls: OutageControls;
    // Why this editor cannot send any more; it can still be closed.
    hold: string | null;
    onSubmit: (change: OutageChange) => Promise<Submitted>;
    attempt: Repeats | null | undefined;
    onClose: () => void;
}) {
    const t = useTranslations("Outages");
    const proposals = useTranslations("ChangeRequests");
    const section = useRef<HTMLElement>(null);
    const closeButton = useRef<HTMLButtonElement>(null);
    useHeldFocus(hold, section, closeButton);
    const heading = outage ? t("editOutage") : t("reportOutage");
    const changeOf = (data: FormData): OutageChange => {
        const values = outageValues(data, timezone, t);
        const reason = formText(data, "reason");
        return outage
            ? { action: "update", outage, values, reason }
            : { action: "create", values, reason };
    };
    return (
        <section aria-label={heading} ref={section}>
            <h3>{heading}</h3>
            {stale && (
                <StaleChanges
                    stale={stale}
                    controls={controls}
                    timezone={timezone}
                    onDiscard={onClose}
                />
            )}
            {hold && <Notice>{hold}</Notice>}
            <ActionForm
                permitted={controls.editable}
                pending={controls.pending}
                success={null}
                submit={
                    direct
                        ? outage
                            ? t("saveOutageChanges")
                            : t("saveOutage")
                        : proposals("send")
                }
                attempt={attempt && { repeats: repeatsWith(attempt, changeOf) }}
                onSubmit={(data) => onSubmit(changeOf(data))}
            >
                {!direct && <ProposalReason />}
                <OutageFields
                    outage={outage}
                    timezone={timezone}
                    ceilings={ceilings}
                />
            </ActionForm>
            <div className="button-group">
                <button
                    ref={closeButton}
                    className="button secondary"
                    type="button"
                    disabled={!controls.close}
                    onClick={onClose}
                >
                    {t("closeEditor")}
                </button>
            </div>
        </section>
    );
}

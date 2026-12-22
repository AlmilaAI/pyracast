"use client";
import { useLocale, useTranslations } from "next-intl";
import { useEffect, useId, useRef, useState, type RefObject } from "react";
import { ApiError, DisplayError } from "@/lib/api/errors";
import {
    ambiguousThousandsDot,
    scaleDecimal,
    unscaleDecimal,
    type ThousandsDotIssue,
    type UnitScale,
} from "@/lib/format/number";
import {
    fromPlantDay,
    fromPlantInput,
    instant,
    plantDay,
    toPlantInput,
} from "@/lib/format/time";
import { useFormat } from "@/lib/format/use-format";
import { serverTrim } from "@/lib/idempotency";
import type { components } from "@/lib/schema";
import { decimalValue } from "@/features/portfolio/decimal";
import {
    ActionForm,
    Field,
    Select,
    TextAreaField,
    formText,
    useFieldError,
    type Submitted,
} from "@/ui/form";
import { usePlantUnits, type DisplayUnits } from "@/ui/plant-units";
import {
    ThousandsDotWarning,
    thousandsDotText,
} from "@/ui/thousands-dot-warning";
import { Notice } from "@/ui/ui";
import { useLabel } from "@/ui/vocabulary";
import { dayAfter, plantMidnight } from "@/lib/outage-days";
import {
    LargeUpdateConfirmNotice,
    type LargeUpdateConfirmation,
} from "@/ui/forecast-update-feedback";
import { PlanFields, plannedValues } from "./plan-fields";
import { ProposalReason } from "./proposal-reason";
import { isPartial, type Effect } from "@/lib/outages";
import {
    type Outage,
    type OutageChange,
    type OutageControls,
    type Stale,
} from "./model";
import styles from "./outage-editor.module.css";
import { StaleChanges } from "./stale-changes";
import { capacityOn, type CapacityRow } from "../workspace/capacity-rows";

// `capacityHref` links an administrator to the capacity rows; a viewer, who cannot change them, gets none.
export type Ceilings = {
    rows: CapacityRow[];
    capacityHref: string | null;
};

const INCIDENT_KINDS = [
    "inverter",
    "panels",
    "maintenance",
    "grid",
    "price",
    "other",
    "multiple",
] as const satisfies readonly components["schemas"]["IncidentKindEnum"][];

const EFFECTS = [
    "plant_stopped",
    "stations_out",
    "reduced_capacity",
    "unknown",
] as const satisfies readonly Effect[];

const EFFECT_LABELS = {
    plant_stopped: "totalOutage",
    stations_out: "stationsOut",
    reduced_capacity: "reducedPanels",
    unknown: "unknownImpact",
} as const satisfies Record<Effect, string>;

type Translate = ReturnType<typeof useTranslations<"Outages">>;
// A day field carries the API's name too, so a refusal of `starts_at` or `ends_at` lands on the control shown.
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

export function OutageDayField({
    label,
    name,
    timezone,
    filledFrom,
    min,
    hint,
    required,
    onEdit,
}: {
    label: string;
    name: OutageTimeName;
    timezone: string;
    filledFrom: string | number | null | undefined;
    min?: string;
    hint?: string;
    required?: boolean;
    onEdit?: (value: string) => void;
}) {
    const [day] = useState(() =>
        toPlantInput(filledFrom, timezone).slice(0, 10),
    );
    return (
        <Field
            label={label}
            name={name}
            type="date"
            defaultValue={day}
            min={min}
            max={plantDay(timezone)}
            hint={hint}
            required={required}
            onChange={onEdit && ((event) => onEdit(event.currentTarget.value))}
        />
    );
}

export function plantInstant(
    data: FormData,
    name: OutageTimeName,
    timezone: string,
    t: Translate,
    { ahead = false }: { ahead?: boolean } = {},
): string | null {
    const value = formText(data, name);
    if (!value) return null;
    const original = formText(data, originalInstantName(name));
    const instant =
        value === toPlantInput(original, timezone)
            ? original
            : fromPlantInput(value, timezone);
    if (!instant) throw new DisplayError(t("nonexistentTime"));
    if (!ahead && Date.parse(instant) > Date.now())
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
    scale: UnitScale = 1,
): components["schemas"]["IncidentInput"] {
    const effect = EFFECTS.find((value) => value === data.get("effect"));
    if (!effect) throw new DisplayError(t("chooseAValidOutageType"));
    const partial = isPartial(effect);
    const planning = { ahead: effect === "plant_stopped" };
    const starts = partial
        ? plantMidnight(data, "starts_at", timezone, t)
        : plantInstant(data, "starts_at", timezone, t, planning);
    const ends = partial
        ? plantMidnight(data, "ends_at", timezone, t)
        : plantInstant(data, "ends_at", timezone, t, planning);
    if (!starts)
        throw new DisplayError(
            t(partial ? "chooseFirstDay" : "enterTheOutageStart"),
        );
    if (ends && Date.parse(ends) <= Date.parse(starts))
        throw new DisplayError(
            t(partial ? "backAfterFirstDay" : "resolutionAfterStart"),
        );
    const expectedReturnOn =
        partial && !ends ? formText(data, "expected_return_on") || null : null;
    if (
        expectedReturnOn &&
        expectedReturnOn <= toPlantInput(starts, timezone).slice(0, 10)
    )
        throw new ApiError(t("backAfterFirstDay"), {
            fields: { expected_return_on: t("backAfterFirstDay") },
        });
    const kind = INCIDENT_KINDS.find((value) => value === data.get("kind"));
    if (!kind) throw new DisplayError(t("chooseAValidOutageType"));
    const stations =
        effect === "stations_out"
            ? data.getAll("stations_out").map(Number)
            : [];
    if (effect === "stations_out" && !stations.length)
        throw new ApiError(t("chooseStations"), {
            fields: { stations_out: t("chooseStations") },
        });
    const panels = formText(data, "available_dc_mw").trim();
    const parsedPanels = decimalValue(panels);
    if (
        effect === "reduced_capacity" &&
        (parsedPanels === undefined || Number.isNaN(parsedPanels))
    )
        throw new DisplayError(t("capacityRequired"));
    return {
        kind,
        title: serverTrim(formText(data, "title")),
        notes: serverTrim(formText(data, "notes")),
        starts_at: starts,
        ends_at: ends,
        expected_return_on: expectedReturnOn,
        effect,
        stations_out: stations,
        available_dc_mw:
            effect === "reduced_capacity" && parsedPanels !== undefined
                ? unscaleDecimal(parsedPanels, scale)
                : null,
    };
}

function StationChoice({
    count,
    chosen,
    capacityHref,
}: {
    count: number | null | undefined;
    chosen: readonly number[];
    capacityHref: string | null;
}) {
    const t = useTranslations("Outages");
    const help = useId();
    const error = useFieldError("stations_out");
    if (!count)
        return (
            <Notice>
                {capacityHref ? (
                    <a href={capacityHref}>{t("stationCountMissing")}</a>
                ) : (
                    t("stationCountMissingViewer")
                )}
            </Notice>
        );
    return (
        <fieldset
            className={styles.stations}
            aria-describedby={error ? `${help} ${help}-error` : help}
        >
            <legend>{t("stationsLegend")}</legend>
            <p className="field-hint" id={help}>
                {t("stationsHelp")}
            </p>
            {error && (
                <p className="field-error" id={`${help}-error`}>
                    {error}
                </p>
            )}
            <div className={styles.grid}>
                {Array.from({ length: count }, (_, index) => index + 1).map(
                    (number) => (
                        <label key={number} className={styles.station}>
                            <input
                                type="checkbox"
                                name="stations_out"
                                value={number}
                                defaultChecked={chosen.includes(number)}
                                aria-label={t("station", { number })}
                            />
                            <span aria-hidden="true">{number}</span>
                        </label>
                    ),
                )}
            </div>
        </fieldset>
    );
}

export function OutageFields({
    outage,
    candidate,
    timezone,
    ceilings,
    inputUnits,
    dotIssue,
    onPanelsChange,
    onConfirmDecimal,
}: {
    outage?: Outage;
    candidate?: { starts_at: string; ends_at: string | null; title: string };
    timezone: string;
    ceilings?: Ceilings;
    inputUnits: DisplayUnits;
    dotIssue?: ThousandsDotIssue | null;
    onPanelsChange?: () => void;
    onConfirmDecimal?: (typed: string) => void;
}) {
    const t = useTranslations("Outages");
    const format = useFormat();
    const label = useLabel();
    const [effect, setEffect] = useState<Effect>(
        outage?.effect ?? (candidate ? "unknown" : "plant_stopped"),
    );
    const initialPanels = format.editableDecimal(
        outage?.available_dc_mw == null
            ? null
            : scaleDecimal(outage.available_dc_mw, inputUnits.scale),
    );
    const [panelsText, setPanelsText] = useState(initialPanels);
    const [period, setPeriod] = useState(() => ({
        starts: instant(
            outage?.starts_at ?? candidate?.starts_at ?? startOfCurrentMinute(),
        )?.toISOString(),
        ends: instant(outage?.ends_at ?? candidate?.ends_at)?.toISOString(),
    }));
    const [expectedReturnOn, setExpectedReturnOn] = useState(
        outage?.expected_return_on ?? "",
    );
    const partial = isPartial(effect);
    // The fields of the other effect are mounted again from this draft, so a change of effect keeps the entered period.
    const edit = (end: keyof typeof period) => (value: string) => {
        const at = partial
            ? fromPlantDay(value, timezone)
            : fromPlantInput(value, timezone);
        setPeriod((draft) => ({
            ...draft,
            [end]: value ? (at ?? draft[end]) : undefined,
        }));
    };
    const startDay = toPlantInput(period.starts, timezone).slice(0, 10);
    const capacity =
        startDay && ceilings ? capacityOn(ceilings.rows, startDay) : undefined;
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
                    required={outage?.title !== ""}
                />
            </div>
            <Select
                label={t("capacityImpact")}
                name="effect"
                value={effect}
                onChange={(event) =>
                    setEffect(
                        EFFECTS.find((value) => value === event.target.value) ??
                            "plant_stopped",
                    )
                }
            >
                {EFFECTS.map((value) => (
                    <option key={value} value={value}>
                        {t(EFFECT_LABELS[value])}
                    </option>
                ))}
            </Select>
            {partial ? (
                <>
                    <div className="form-grid">
                        <OutageDayField
                            label={t("firstDayOut")}
                            name="starts_at"
                            timezone={timezone}
                            filledFrom={period.starts}
                            min={ceilings?.rows.at(-1)?.first_day}
                            hint={!candidate ? t("backdateHelp") : undefined}
                            onEdit={edit("starts")}
                            required
                        />
                        <OutageDayField
                            label={t("backInServiceOptional")}
                            name="ends_at"
                            timezone={timezone}
                            filledFrom={period.ends}
                            onEdit={edit("ends")}
                        />
                    </div>
                    {!period.ends && (
                        <Field
                            label={t("expectedBackOn")}
                            name="expected_return_on"
                            type="date"
                            hint={t("expectedBackOnHelp")}
                            value={expectedReturnOn}
                            min={startDay ? dayAfter(startDay) : undefined}
                            onChange={(event) =>
                                setExpectedReturnOn(event.currentTarget.value)
                            }
                        />
                    )}
                </>
            ) : (
                <div className="form-grid">
                    <OutageTimeField
                        label={t("startedAt")}
                        name="starts_at"
                        timezone={timezone}
                        filledFrom={period.starts}
                        onEdit={edit("starts")}
                        required
                    />
                    <OutageTimeField
                        label={t("resolvedAtOptional")}
                        name="ends_at"
                        timezone={timezone}
                        filledFrom={period.ends}
                        onEdit={edit("ends")}
                    />
                </div>
            )}
            {effect === "stations_out" && ceilings && capacity && (
                <StationChoice
                    count={capacity.inverter_station_count}
                    chosen={outage?.stations_out ?? []}
                    capacityHref={ceilings.capacityHref}
                />
            )}
            {effect === "reduced_capacity" && (
                <>
                    <div>
                        <Field
                            label={t("availablePanelDCCapacityMW", {
                                unit: inputUnits.dc_power,
                            })}
                            name="available_dc_mw"
                            inputMode="decimal"
                            max={
                                capacity
                                    ? scaleDecimal(
                                          capacity.dc_capacity_mw,
                                          inputUnits.scale,
                                      )
                                    : undefined
                            }
                            hint={
                                capacity
                                    ? t("capacityCeiling", {
                                          value: format.recordedScaled(
                                              capacity.dc_capacity_mw,
                                              inputUnits.scale,
                                          ),
                                          unit: inputUnits.dc_power,
                                      })
                                    : undefined
                            }
                            value={panelsText}
                            onChange={(event) => {
                                setPanelsText(event.currentTarget.value);
                                onPanelsChange?.();
                            }}
                        />
                        {dotIssue && onConfirmDecimal && (
                            <ThousandsDotWarning
                                issue={dotIssue}
                                unit={inputUnits.dc_power}
                                onUseWhole={(whole) => {
                                    setPanelsText(whole);
                                    onPanelsChange?.();
                                }}
                                onConfirm={onConfirmDecimal}
                            />
                        )}
                    </div>
                    <p className="fine">{t("panelsHelp")}</p>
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
    planning,
    stale,
    timezone,
    ceilings,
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
}: {
    outage?: Outage;
    planning: boolean;
    stale: Stale | null;
    timezone: string;
    ceilings?: Ceilings;
    direct: boolean;
    controls: OutageControls;
    // Why this editor cannot send any more; it can still be closed.
    hold: string | null;
    largeConfirm?: LargeUpdateConfirmation | null;
    onConfirmLarge?: () => void;
    onDismissConfirm?: () => void;
    onFormEdit?: () => void;
    onSubmit: (change: OutageChange) => Promise<Submitted>;
    attempt: Repeats | null | undefined;
    onClose: () => void;
}) {
    const t = useTranslations("Outages");
    const proposals = useTranslations("ChangeRequests");
    const configText = useTranslations("PlantConfiguration");
    const locale = useLocale();
    const format = useFormat();
    const liveUnits = usePlantUnits();
    const [inputUnits] = useState(liveUnits);
    const [confirmedDecimal, setConfirmedDecimal] = useState<string | null>(
        null,
    );
    const [dotIssue, setDotIssue] = useState<ThousandsDotIssue | null>(null);
    const initialPanels = format.editableDecimal(
        outage?.available_dc_mw == null
            ? null
            : scaleDecimal(outage.available_dc_mw, inputUnits.scale),
    );
    const section = useRef<HTMLElement>(null);
    const closeButton = useRef<HTMLButtonElement>(null);
    useHeldFocus(hold, section, closeButton);
    const heading = planning
        ? t(outage ? "editPlan" : "planOutage")
        : t(outage ? "editOutage" : "reportOutage");
    const submitLabel = direct
        ? outage
            ? t("saveOutageChanges")
            : t("saveOutage")
        : proposals("send");
    const changeOf = (data: FormData): OutageChange => {
        const { values, further } = planning
            ? plannedValues(data, timezone, t, outage)
            : {
                  values: outageValues(data, timezone, t, inputUnits.scale),
                  further: [],
              };
        const reason = formText(data, "reason");
        return outage
            ? { action: "update", outage, values, reason }
            : { action: "create", values, further, reason };
    };
    const closeAction = (
        <button
            ref={closeButton}
            className="button secondary"
            type="button"
            disabled={!controls.close}
            onClick={onClose}
        >
            {t("closeEditor")}
        </button>
    );
    return (
        <section className={styles.editor} aria-label={heading} ref={section}>
            <h3>{heading}</h3>
            {liveUnits.scale !== inputUnits.scale && (
                <Notice>
                    {configText("unitChangedDuringEdit", {
                        current: liveUnits.dc_power,
                        form: inputUnits.dc_power,
                    })}
                </Notice>
            )}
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
                        const dateInput =
                            section.current?.querySelector<HTMLElement>(
                                'input[name="starts_at"], input[name="ends_at"]',
                            );
                        dateInput?.focus();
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
                actions={closeAction}
                onSubmit={(data) => {
                    if (data.get("effect") === "reduced_capacity") {
                        const dot = ambiguousThousandsDot(
                            formText(data, "available_dc_mw"),
                            inputUnits.scale,
                            initialPanels,
                            confirmedDecimal,
                            locale,
                        );
                        if (dot) {
                            setDotIssue(dot);
                            return Promise.reject(
                                new DisplayError(
                                    thousandsDotText(
                                        dot,
                                        inputUnits.dc_power,
                                        format,
                                        configText,
                                    ),
                                ),
                            );
                        }
                    }
                    setDotIssue(null);
                    return onSubmit(changeOf(data));
                }}
            >
                {planning ? (
                    <PlanFields
                        outage={outage}
                        timezone={timezone}
                        several={direct && !outage}
                    />
                ) : (
                    <OutageFields
                        outage={outage}
                        timezone={timezone}
                        ceilings={ceilings}
                        inputUnits={inputUnits}
                        dotIssue={dotIssue}
                        onPanelsChange={() => {
                            setConfirmedDecimal(null);
                            setDotIssue(null);
                            onFormEdit?.();
                        }}
                        onConfirmDecimal={(typed) => {
                            setConfirmedDecimal(typed);
                            setDotIssue(null);
                        }}
                    />
                )}
                {!direct && <ProposalReason />}
            </ActionForm>
            {!controls.editable && (
                <div className="button-group">{closeAction}</div>
            )}
        </section>
    );
}

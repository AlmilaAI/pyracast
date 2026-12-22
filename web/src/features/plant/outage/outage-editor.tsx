"use client";
import { useLocale, useTranslations } from "next-intl";
import { useEffect, useId, useRef, useState } from "react";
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
import { revealElement } from "@/lib/on-demand";
import { PlanFields, plannedValues } from "./plan-fields";
import { isPartial, type Effect } from "@/lib/outages";
import {
    type FoundStop,
    type Outage,
    type OutageChange,
    type Period,
    type Stale,
} from "./model";
import styles from "./outage-editor.module.css";
import {
    OutageTimeField,
    plantInstant,
    startOfCurrentMinute,
    type OutageTimeName,
    type Translate,
} from "./outage-time";
import {
    OutageWorkflowForm,
    type OutageFormState,
} from "./outage-workflow-form";
import { capacityOn, type CapacityRow } from "../workspace/capacity-rows";

export { useHeldFocus } from "./outage-workflow-form";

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
    candidate?: {
        starts_at: string;
        ends_at: string | null;
        effect: Effect;
        title: string;
    };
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
    const [effect, setEffect] = useState<Effect | "">(
        outage?.effect ?? candidate?.effect ?? "",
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
            <Select
                label={t("capacityImpact")}
                name="effect"
                value={effect}
                onChange={(event) =>
                    setEffect(
                        EFFECTS.find((value) => value === event.target.value) ??
                            "",
                    )
                }
                required
            >
                {!effect && <option value="">{t("chooseEffect")}</option>}
                {EFFECTS.map((value) => (
                    <option key={value} value={value}>
                        {t(EFFECT_LABELS[value])}
                    </option>
                ))}
            </Select>
            {!effect ? null : partial ? (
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
                    {outage && !period.ends && (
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
                    label={t("titleOptional")}
                    name="title"
                    defaultValue={outage?.title ?? candidate?.title}
                />
            </div>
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
    foundStop,
    planning,
    stopHours,
    stale,
    ceilings,
    onSubmit,
    onClose,
    ...form
}: OutageFormState & {
    outage?: Outage;
    foundStop?: FoundStop;
    planning: boolean;
    stopHours?: Period[];
    stale: Stale | null;
    ceilings?: Ceilings;
    onSubmit: (change: OutageChange) => Promise<Submitted>;
    onClose: () => void;
}) {
    const { timezone, direct } = form;
    const t = useTranslations("Outages");
    const candidates = useTranslations("OutageCandidates");
    const configText = useTranslations("PlantConfiguration");
    const locale = useLocale();
    const format = useFormat();
    const title = useRef<HTMLHeadingElement>(null);
    useEffect(() => {
        revealElement(title.current);
    }, []);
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
    const heading = planning
        ? t(outage ? "editPlan" : "planOutage")
        : t(outage ? "editOutage" : "reportOutage");
    const changeOf = (data: FormData): OutageChange => {
        const { values, further } = planning
            ? plannedValues(data, timezone, t, outage)
            : {
                  values: outageValues(data, timezone, t, inputUnits.scale),
                  further: [],
              };
        return outage
            ? { action: "update", outage, values }
            : { action: "create", values, further };
    };
    return (
        <section className={styles.editor} aria-label={heading}>
            <h3 ref={title} tabIndex={-1}>
                {heading}
            </h3>
            {liveUnits.scale !== inputUnits.scale && (
                <Notice>
                    {configText("unitChangedDuringEdit", {
                        current: liveUnits.dc_power,
                        form: inputUnits.dc_power,
                    })}
                </Notice>
            )}
            <OutageWorkflowForm
                {...form}
                stale={stale}
                saveLabel={t("save")}
                dismissFocus='input[name="starts_at"], input[name="ends_at"]'
                changeOf={changeOf}
                onDiscard={onClose}
                close={{ label: t("closeForm"), onClose }}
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
                        stopHours={stopHours}
                    />
                ) : (
                    <OutageFields
                        outage={outage}
                        candidate={
                            foundStop && {
                                ...foundStop,
                                effect: "plant_stopped",
                                title: candidates("recordTitles.full_stop"),
                            }
                        }
                        timezone={timezone}
                        ceilings={ceilings}
                        inputUnits={inputUnits}
                        dotIssue={dotIssue}
                        onPanelsChange={() => {
                            setConfirmedDecimal(null);
                            setDotIssue(null);
                        }}
                        onConfirmDecimal={(typed) => {
                            setConfirmedDecimal(typed);
                            setDotIssue(null);
                        }}
                    />
                )}
            </OutageWorkflowForm>
        </section>
    );
}

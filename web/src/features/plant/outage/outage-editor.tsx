"use client";
import { useLocale, useTranslations } from "next-intl";
import { useEffect, useRef, useState } from "react";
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
    type Submitted,
} from "@/ui/form";
import { usePlantUnits, type DisplayUnits } from "@/ui/plant-units";
import { RadioGroup } from "@/ui/radio-group";
import {
    ThousandsDotWarning,
    thousandsDotText,
} from "@/ui/thousands-dot-warning";
import { Notice } from "@/ui/ui";
import { useLabel } from "@/ui/vocabulary";
import {
    dayAfter,
    PLANNING_DAYS,
    plantMidnight,
    returnOpen,
} from "@/lib/outage-days";
import { revealElement } from "@/lib/on-demand";
import { PlanFields, plannedValues } from "./plan-fields";
import { isPartial, type Effect } from "@/lib/outages";
import {
    type FoundStop,
    type Outage,
    type OutageChange,
    type OutageRow,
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
import { openStationStarts, openStop } from "./open-records";
import {
    sizesRecorded,
    StationChoice,
    useStatedStations,
} from "./station-choice";
import { capacityOn, type CapacityRow } from "../workspace/capacity-rows";

// `direct`: the person may also say how many stations the plant has.
export type Ceilings = {
    rows: CapacityRow[];
    direct: boolean;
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

// The type a report starts with; the other effects do not tell the cause, so the person is asked.
const USUAL_KIND: Partial<Record<Effect, Outage["kind"]>> = {
    stations_out: "inverter",
    reduced_capacity: "panels",
};

const EFFECT_LABELS = {
    plant_stopped: "totalOutage",
    stations_out: "stationsOut",
    reduced_capacity: "reducedPanels",
    unknown: "unknownImpact",
} as const satisfies Record<Effect, string>;

function OutageDayField({
    label,
    name,
    timezone,
    filledFrom,
    min,
    lastDay = 0,
    hint,
    required,
    onEdit,
}: {
    label: string;
    name: OutageTimeName;
    timezone: string;
    filledFrom: string | number | null | undefined;
    min?: string;
    // Counted in days from today.
    lastDay?: number;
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
            max={plantDay(timezone, lastDay)}
            hint={hint}
            required={required}
            onChange={onEdit && ((event) => onEdit(event.currentTarget.value))}
        />
    );
}

const STANDS_TOMORROW = "stands_tomorrow";
const STANDS = "yes";

// Whoever reports a stop that just began decides tomorrow's forecast with its end, so an open end is asked about. "No"
// carries the midnight that followed the choice, which stays its meaning when the form is sent after that midnight.
function StandsTomorrow({ timezone }: { timezone: string }) {
    const t = useTranslations("Outages");
    const nextMidnight = () =>
        fromPlantDay(plantDay(timezone, 1), timezone) ?? "";
    const [midnight, setMidnight] = useState(nextMidnight);
    const [stands, setStands] = useState<boolean>();
    return (
        <RadioGroup
            name={STANDS_TOMORROW}
            legend={t("standsTomorrow")}
            value={stands === undefined ? "" : stands ? STANDS : midnight}
            options={[
                [midnight, t("runsTomorrow")],
                [STANDS, t("standsUntilUnknown")],
            ]}
            required
            onChange={(chosen) => {
                setStands(chosen === STANDS);
                if (chosen !== STANDS) setMidnight(nextMidnight());
            }}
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
    if (!effect) throw new DisplayError(t("effectRequired"));
    const partial = isPartial(effect);
    const standsTomorrow = formText(data, STANDS_TOMORROW);
    const runsFrom = standsTomorrow === STANDS ? "" : standsTomorrow;
    const planning = { ahead: effect === "plant_stopped" };
    const starts = partial
        ? plantMidnight(data, "starts_at", timezone, t)
        : plantInstant(data, "starts_at", timezone, t, planning);
    const ends = partial
        ? plantMidnight(data, "ends_at", timezone, t)
        : runsFrom || plantInstant(data, "ends_at", timezone, t, planning);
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

export function OutageFields({
    outage,
    candidate,
    timezone,
    outages,
    onShowRecord,
    ceilings,
    allowPriceStop = true,
    inServiceDcMw = null,
    otherInServiceDcMw,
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
    outages: readonly OutageRow[];
    // Left out where the form cannot give way to a record.
    onShowRecord?: (id: number) => void;
    ceilings?: Ceilings;
    allowPriceStop?: boolean;
    inServiceDcMw?: number | null;
    otherInServiceDcMw?: Record<string, number | null>;
    inputUnits: DisplayUnits;
    dotIssue?: ThousandsDotIssue | null;
    onPanelsChange?: () => void;
    onConfirmDecimal?: (typed: string) => void;
}) {
    const t = useTranslations("Outages");
    const format = useFormat();
    const label = useLabel();
    // The version a record was opened in stands; the evidence of a found stop may still be renewed.
    const [opened] = useState(() => ({
        starts_at: outage?.starts_at ?? startOfCurrentMinute(),
        ends_at: outage?.ends_at,
        effect: outage?.effect,
        kind: outage?.kind,
    }));
    const facts = candidate ?? opened;
    const [chosenEffect, setChosenEffect] = useState<Effect>();
    const effect = chosenEffect ?? facts.effect ?? "";
    const [chosenKind, setChosenKind] = useState(opened.kind);
    const initialPanels = format.editableDecimal(
        outage?.available_dc_mw == null
            ? null
            : scaleDecimal(outage.available_dc_mw, inputUnits.scale),
    );
    const [panelsText, setPanelsText] = useState(initialPanels);
    // `openedWith` keeps an edited field mounted when the evidence behind it is renewed; an unedited one is filled again.
    const [edited, setEdited] = useState<
        Partial<Record<OutageTimeName, { openedWith: string; value: string }>>
    >({});
    const found = {
        starts_at: instant(facts.starts_at)?.toISOString() ?? "",
        ends_at: instant(facts.ends_at)?.toISOString() ?? "",
    };
    const starts = edited.starts_at?.value ?? found.starts_at;
    const ends = edited.ends_at?.value ?? found.ends_at;
    const [expectedReturnOn, setExpectedReturnOn] = useState(
        outage?.expected_return_on ?? "",
    );
    const partial = isPartial(effect);
    const lastReturnDay =
        effect === "stations_out" && outage?.ends_at ? PLANNING_DAYS + 1 : 1;
    // The fields of the other effect are mounted again from this draft, so a change of effect keeps the entered period.
    const edit = (name: OutageTimeName) => (value: string) => {
        const at = partial
            ? fromPlantDay(value, timezone)
            : fromPlantInput(value, timezone);
        setEdited((current) => ({
            ...current,
            [name]: {
                openedWith: current[name]?.openedWith ?? found[name],
                value: value ? (at ?? current[name]?.value ?? found[name]) : "",
            },
        }));
    };
    const fieldKey = (name: OutageTimeName) =>
        `${name} ${edited[name]?.openedWith ?? found[name]}`;
    const startDay = toPlantInput(starts, timezone).slice(0, 10);
    const today = plantDay(timezone);
    const kinds =
        !allowPriceStop && opened.kind !== "price"
            ? INCIDENT_KINDS.filter((item) => item !== "price")
            : INCIDENT_KINDS;
    const rawKind =
        chosenKind ??
        (candidate ? "other" : effect && USUAL_KIND[effect]) ??
        "";
    const kind = kinds.some((item) => item === rawKind) ? rawKind : "";
    // An answer already given stays on the form when midnight passes.
    const [dayBeforeOpened] = useState(() => plantDay(timezone, -1));
    const asksAboutTomorrow =
        effect === "plant_stopped" &&
        !outage &&
        !candidate &&
        !ends &&
        startDay >= dayBeforeOpened &&
        startDay <= today;
    const capacity =
        startDay && ceilings ? capacityOn(ceilings.rows, startDay) : undefined;
    const todayCapacity = ceilings
        ? capacityOn(ceilings.rows, today)
        : undefined;
    const otherInService =
        outage && otherInServiceDcMw && String(outage.id) in otherInServiceDcMw
            ? (otherInServiceDcMw[String(outage.id)] ?? null)
            : inServiceDcMw;
    const inServiceNow =
        !ends &&
        capacity &&
        todayCapacity &&
        capacity.entry === todayCapacity.entry
            ? otherInService
            : null;
    const repeats = (since: string) =>
        !ends || Date.parse(ends) > Date.parse(since);
    const standing =
        onShowRecord && effect && !partial
            ? openStop(outages, outage?.id)
            : undefined;
    const expectedReturn = (
        <Field
            label={t("expectedBackOn")}
            name="expected_return_on"
            type="date"
            hint={t("expectedBackOnHelp")}
            value={expectedReturnOn}
            min={startDay ? dayAfter(startDay) : undefined}
            onChange={(event) => setExpectedReturnOn(event.currentTarget.value)}
        />
    );
    return (
        <>
            <Select
                label={t("capacityImpact")}
                name="effect"
                value={effect}
                onChange={(event) =>
                    setChosenEffect(
                        EFFECTS.find((value) => value === event.target.value),
                    )
                }
                required
            >
                {!effect && <option value="">{t("choose")}</option>}
                {EFFECTS.map((value) => (
                    <option key={value} value={value}>
                        {t(EFFECT_LABELS[value])}
                    </option>
                ))}
            </Select>
            {standing && repeats(standing.starts_at) && (
                <Notice>
                    {t("stopStands", {
                        time: format.time(standing.starts_at, timezone),
                    })}{" "}
                    <button
                        type="button"
                        className="text-button"
                        onClick={() => onShowRecord?.(standing.id)}
                    >
                        {t("openRecord")}
                    </button>
                </Notice>
            )}
            {!effect ? null : partial ? (
                <>
                    <div className="form-grid">
                        <OutageDayField
                            key={fieldKey("starts_at")}
                            label={t("firstDayOut")}
                            name="starts_at"
                            timezone={timezone}
                            filledFrom={starts}
                            min={ceilings?.rows.at(-1)?.first_day}
                            hint={!candidate ? t("backdateHelp") : undefined}
                            onEdit={edit("starts_at")}
                            required
                        />
                        <OutageDayField
                            key={fieldKey("ends_at")}
                            label={t("backInServiceOptional")}
                            name="ends_at"
                            timezone={timezone}
                            filledFrom={ends}
                            lastDay={lastReturnDay}
                            onEdit={edit("ends_at")}
                        />
                    </div>
                    {!ends &&
                        !candidate &&
                        (outage ? (
                            expectedReturn
                        ) : (
                            <details>
                                <summary>{t("addExpectedBackOn")}</summary>
                                {expectedReturn}
                            </details>
                        ))}
                </>
            ) : (
                <div className="form-grid">
                    <OutageTimeField
                        key={fieldKey("starts_at")}
                        label={t("startedAt")}
                        name="starts_at"
                        timezone={timezone}
                        filledFrom={starts}
                        onEdit={edit("starts_at")}
                        required
                    />
                    <OutageTimeField
                        key={fieldKey("ends_at")}
                        label={t("resolvedAtOptional")}
                        name="ends_at"
                        timezone={timezone}
                        filledFrom={ends}
                        onEdit={edit("ends_at")}
                    />
                </div>
            )}
            {asksAboutTomorrow && <StandsTomorrow timezone={timezone} />}
            {effect === "stations_out" && ceilings && capacity && (
                <StationChoice
                    capacity={capacity}
                    ceilings={ceilings}
                    units={inputUnits}
                    openSince={openStationStarts(outages, outage?.id)}
                    timezone={timezone}
                    refuses={repeats}
                    panelsOffered
                    chosen={outage?.stations_out ?? []}
                    hint={[
                        t("stationsHelp"),
                        !sizesRecorded(capacity) && t("stationsDifferHelp"),
                        // Some of these stations can be reported back on their own.
                        ceilings.direct &&
                            outage &&
                            outage.stations_out.length > 1 &&
                            returnOpen(outage) &&
                            t("stationsReturnHelp"),
                    ]
                        .filter(Boolean)
                        .join(" ")}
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
                                    ? inServiceNow !== null
                                        ? t("capacityCeilingWithInService", {
                                              value: format.recordedScaled(
                                                  capacity.dc_capacity_mw,
                                                  inputUnits.scale,
                                              ),
                                              unit: inputUnits.dc_power,
                                              inService: format.panelPower(
                                                  inServiceNow,
                                                  inputUnits,
                                              ),
                                          })
                                        : t("capacityCeiling", {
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
                    <p className="fine">
                        {t(
                            inServiceNow !== null
                                ? "panelsHelpWithOtherLosses"
                                : "panelsHelp",
                        )}
                    </p>
                </>
            )}
            <div className="form-grid">
                <Select
                    label={t("outageType")}
                    name="kind"
                    value={kind}
                    onChange={(event) =>
                        setChosenKind(
                            kinds.find((value) => value === event.target.value),
                        )
                    }
                    required
                >
                    {!kind && <option value="">{t("choose")}</option>}
                    {kinds.map((item) => (
                        <option key={item} value={item}>
                            {label("IncidentKind", item)}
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
    outages,
    onShowRecord,
    ceilings,
    allowPriceStop = true,
    inServiceDcMw = null,
    otherInServiceDcMw,
    onSubmit,
    onClose,
    ...form
}: OutageFormState & {
    outage?: Outage;
    foundStop?: FoundStop;
    planning: boolean;
    stopHours?: Period[];
    stale: Stale | null;
    outages: readonly OutageRow[];
    onShowRecord: (id: number) => void;
    ceilings?: Ceilings;
    allowPriceStop?: boolean;
    inServiceDcMw?: number | null;
    otherInServiceDcMw?: Record<string, number | null>;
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
    const statedStations = useStatedStations(inputUnits.scale);
    const changeOf = (data: FormData): OutageChange => {
        const stations = statedStations(data);
        const { values, further } = planning
            ? plannedValues(data, timezone, t, outage)
            : {
                  values: outageValues(data, timezone, t, inputUnits.scale),
                  further: [],
              };
        return outage
            ? { action: "update", outage, values, stations }
            : { action: "create", values, further, stations };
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
                dateField='input[name="starts_at"], input[name="ends_at"]'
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
                        outages={outages}
                        ceilings={ceilings}
                        allowPriceStop={allowPriceStop}
                        inputUnits={inputUnits}
                    />
                ) : (
                    <OutageFields
                        outage={outage}
                        candidate={
                            foundStop && {
                                ...foundStop,
                                effect: "plant_stopped",
                                title: candidates("recordTitle"),
                            }
                        }
                        timezone={timezone}
                        outages={outages}
                        onShowRecord={onShowRecord}
                        ceilings={ceilings}
                        allowPriceStop={allowPriceStop}
                        inServiceDcMw={inServiceDcMw}
                        otherInServiceDcMw={otherInServiceDcMw}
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

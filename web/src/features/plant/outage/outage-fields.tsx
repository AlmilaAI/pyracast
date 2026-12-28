"use client";
import { useTranslations } from "next-intl";
import { useState } from "react";
import { ApiError, DisplayError } from "@/lib/api/errors";
import {
    scaleDecimal,
    unscaleDecimal,
    type ThousandsDotIssue,
    type UnitScale,
} from "@/lib/format/number";
import { instant, plantDay, toPlantInput } from "@/lib/format/time";
import { useFormat } from "@/lib/format/use-format";
import { serverTrim } from "@/lib/idempotency";
import { isAhead, returnOpen } from "@/lib/outage-days";
import { isPartial, type Effect } from "@/lib/outages";
import type { components } from "@/lib/schema";
import { decimalValue } from "@/features/portfolio/decimal";
import { Field, Select, TextAreaField, formText } from "@/ui/form";
import type { DisplayUnits } from "@/ui/plant-units";
import { RadioGroup } from "@/ui/radio-group";
import { ThousandsDotWarning } from "@/ui/thousands-dot-warning";
import { Notice } from "@/ui/ui";
import { useLabel } from "@/ui/vocabulary";
import { capacityOn, type CapacityRow } from "../workspace/capacity-rows";
import type { Outage, OutageRow, Period } from "./model";
import { runningStationRecords, runningStop } from "./open-records";
import {
    currentPeriod,
    OutagePeriods,
    statedPeriods,
    usePeriods,
    type PeriodState,
} from "./outage-periods";
import type { EndChoice } from "./outage-end";
import { startOfCurrentMinute, type Translate } from "./outage-time";
import { sizesRecorded, StationChoice } from "./station-choice";

// `direct`: the person may also say how many stations the plant has.
export type Ceilings = {
    rows: CapacityRow[];
    direct: boolean;
};

const INCIDENT_KINDS = [
    "fault",
    "inverter",
    "panels",
    "maintenance",
    "grid",
    "price",
    "other",
    "multiple",
] as const satisfies readonly components["schemas"]["IncidentKindEnum"][];

const EFFECTS = [
    ["plant_stopped", "wholePlant"],
    ["stations_out", "someStations"],
    ["reduced_capacity", "somePanels"],
    ["unknown", "effectNotKnown"],
] as const satisfies readonly (readonly [Effect, string])[];

// What stands still for how long tells the usual reason; a whole plant that just stopped tells none, so it is asked.
const USUAL_KIND: Partial<Record<Effect, Outage["kind"]>> = {
    stations_out: "inverter",
    reduced_capacity: "panels",
};

export function outageValues(
    data: FormData,
    timezone: string,
    t: Translate,
    scale: UnitScale = 1,
): { values: components["schemas"]["IncidentInput"]; further: Period[] } {
    const effect = EFFECTS.find(([value]) => value === data.get("effect"))?.[0];
    if (!effect) throw new DisplayError(t("effectRequired"));
    const stations =
        effect === "stations_out"
            ? data.getAll("stations_out").map(Number)
            : [];
    const { starts_at, ends_at, further } = statedPeriods(
        data,
        isPartial(effect),
        timezone,
        t,
    );
    if (effect === "stations_out" && !stations.length)
        throw new ApiError(t("chooseStations"), {
            fields: { stations_out: t("chooseStations") },
        });
    const kind = INCIDENT_KINDS.find((value) => value === data.get("kind"));
    if (!kind) throw new DisplayError(t("chooseAValidOutageType"));
    const panels = decimalValue(formText(data, "available_dc_mw").trim());
    if (
        effect === "reduced_capacity" &&
        (panels === undefined || Number.isNaN(panels))
    )
        throw new DisplayError(t("capacityRequired"));
    return {
        values: {
            kind,
            title: serverTrim(formText(data, "title")),
            notes: serverTrim(formText(data, "notes")),
            starts_at,
            ends_at,
            effect,
            stations_out: stations,
            available_dc_mw:
                effect === "reduced_capacity" && panels !== undefined
                    ? unscaleDecimal(panels, scale)
                    : null,
        },
        further,
    };
}

type PanelsEntry = {
    inputUnits: DisplayUnits;
    dotIssue?: ThousandsDotIssue | null;
    onPanelsChange?: () => void;
    onConfirmDecimal?: (typed: string) => void;
};

function PanelsField({
    recorded,
    capacity,
    inServiceNow,
    inputUnits,
    dotIssue,
    onPanelsChange,
    onConfirmDecimal,
}: PanelsEntry & {
    recorded: number | null | undefined;
    capacity: CapacityRow | undefined;
    inServiceNow: number | null;
}) {
    const t = useTranslations("Outages");
    const format = useFormat();
    const [panelsText, setPanelsText] = useState(() =>
        format.editableDecimal(
            recorded == null ? null : scaleDecimal(recorded, inputUnits.scale),
        ),
    );
    return (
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
    );
}

// What the person sees the plant's capacity against, on the outage's first day.
function capacityFacts(
    ceilings: Ceilings | undefined,
    startDay: string,
    timezone: string,
) {
    if (!ceilings || !startDay) return {};
    const capacity = capacityOn(ceilings.rows, startDay);
    const today = capacityOn(ceilings.rows, plantDay(timezone));
    return { capacity, asToday: !!capacity && capacity.entry === today?.entry };
}

function usualKind(
    effect: Effect | "",
    { found, ahead }: { found: boolean; ahead: boolean },
): Outage["kind"] | "" {
    if (found) return "other";
    if (ahead) return "maintenance";
    return (effect && USUAL_KIND[effect]) || "";
}

type StartingPoint = {
    effect: Effect | "";
    kind: Outage["kind"] | undefined;
    periods: readonly {
        starts_at: string | number;
        ends_at: string | null;
    }[];
    choice: EndChoice | undefined;
};

function startingPoint(
    outage: Outage | undefined,
    stopHours: readonly Period[],
    one: boolean,
): StartingPoint {
    if (outage)
        return {
            ...outage,
            periods: [outage],
            choice: outage.ends_at ? "given" : "unknown",
        };
    if (stopHours.length)
        return {
            effect: "plant_stopped",
            kind: "price",
            periods: stopHours.slice(0, one ? 1 : undefined),
            choice: "given",
        };
    return {
        effect: "",
        kind: undefined,
        periods: [{ starts_at: startOfCurrentMinute(), ends_at: null }],
        choice: undefined,
    };
}

// The panel capacity in service beside this record.
function besides(
    outage: Outage | undefined,
    others: Record<string, number | null> | undefined,
    all: number | null,
) {
    return outage && others && String(outage.id) in others
        ? (others[String(outage.id)] ?? null)
        : all;
}

function useStationsHint(
    outage: Outage | undefined,
    direct: boolean,
    capacity: CapacityRow | undefined,
) {
    const t = useTranslations("Outages");
    // Some of the stations of a running record can be reported back on their own.
    const some =
        direct &&
        outage &&
        outage.stations_out.length > 1 &&
        returnOpen(outage);
    return [
        t("stationsHelp"),
        capacity && !sizesRecorded(capacity) && t("stationsDifferHelp"),
        some && t("stationsReturnHelp"),
    ]
        .filter(Boolean)
        .join(" ");
}

function StopStands({
    stop,
    timezone,
    onShow,
}: {
    stop: OutageRow;
    timezone: string;
    onShow: (id: number) => void;
}) {
    const t = useTranslations("Outages");
    const format = useFormat();
    return (
        <Notice>
            {t("stopStands", { time: format.time(stop.starts_at, timezone) })}{" "}
            <button
                type="button"
                className="text-button"
                onClick={() => onShow(stop.id)}
            >
                {t("openRecord")}
            </button>
        </Notice>
    );
}

function Remarks({
    title,
    notes,
    suggestedTitle,
}: {
    title: string | undefined;
    notes: string | undefined;
    suggestedTitle: string | undefined;
}) {
    const t = useTranslations("Outages");
    return (
        <details open={!!(title || notes)}>
            <summary>{t("addTitleOrNotes")}</summary>
            <Field
                label={t("incidentTitle")}
                name="title"
                maxLength={200}
                defaultValue={title ?? suggestedTitle}
            />
            <TextAreaField
                label={t("notes")}
                name="notes"
                maxLength={2000}
                defaultValue={notes}
            />
        </details>
    );
}

// The period as it stands on the form; without an end the outage goes on.
type FormPeriod = { starts: string; ends: string; ahead: boolean };

function formPeriod(state: PeriodState, partial: boolean): FormPeriod {
    const [first] = state.entries;
    if (!first) return { starts: "", ends: "", ahead: false };
    const { starts_at, ends_at } = currentPeriod(first, state, partial);
    const ahead = !!starts_at && isAhead(starts_at);
    return {
        starts: starts_at,
        ends: ahead || state.choice === "given" ? ends_at : "",
        ahead,
    };
}

// A job ahead may cover what is out already.
const repeats = ({ ahead, ends }: FormPeriod, running: OutageRow) =>
    !ahead && (!ends || Date.parse(ends) > Date.parse(running.starts_at));

// How much of the plant a partial loss takes out.
function LossSize({
    effect,
    period,
    outage,
    outages,
    timezone,
    ceilings,
    unconfirmed,
    inServiceDcMw,
    otherInServiceDcMw,
    ...panels
}: PanelsEntry & {
    effect: Effect | "";
    period: FormPeriod;
    outage: Outage | undefined;
    outages: readonly OutageRow[];
    timezone: string;
    ceilings: Ceilings | undefined;
    unconfirmed: boolean | undefined;
    inServiceDcMw: number | null;
    otherInServiceDcMw: Record<string, number | null> | undefined;
}) {
    const { capacity, asToday } = capacityFacts(
        ceilings,
        toPlantInput(period.starts, timezone).slice(0, 10),
        timezone,
    );
    const stationsHint = useStationsHint(outage, !!ceilings?.direct, capacity);
    const inServiceNow =
        asToday && !period.ahead && (!period.ends || isAhead(period.ends))
            ? besides(outage, otherInServiceDcMw, inServiceDcMw)
            : null;
    return (
        <>
            {effect === "stations_out" && ceilings && capacity && (
                <StationChoice
                    capacity={capacity}
                    ceilings={ceilings}
                    units={panels.inputUnits}
                    holders={runningStationRecords(outages, outage?.id)}
                    timezone={timezone}
                    refuses={(holder) =>
                        !unconfirmed && repeats(period, holder)
                    }
                    chosen={outage?.stations_out ?? []}
                    hint={stationsHint}
                />
            )}
            {effect === "reduced_capacity" && (
                <PanelsField
                    recorded={outage?.available_dc_mw}
                    capacity={capacity}
                    inServiceNow={inServiceNow}
                    {...panels}
                />
            )}
        </>
    );
}

const iso = (moment: string | number | null | undefined) =>
    instant(moment)?.toISOString() ?? "";

export function OutageFields({
    outage,
    candidate,
    stopHours = [],
    timezone,
    outages,
    onShowRecord,
    ceilings,
    unconfirmed,
    inServiceDcMw = null,
    otherInServiceDcMw,
    ...panels
}: PanelsEntry & {
    outage?: Outage;
    candidate?: {
        starts_at: string;
        ends_at: string | null;
        effect: Effect;
        title: string;
    };
    // The zero-price hours the form starts with.
    stopHours?: readonly Period[];
    timezone: string;
    outages: readonly OutageRow[];
    // Left out where the form cannot give way to a record.
    onShowRecord?: (id: number) => void;
    ceilings?: Ceilings;
    // The record that holds a station out may be the one just sent, whose answer was lost.
    unconfirmed?: boolean;
    inServiceDcMw?: number | null;
    otherInServiceDcMw?: Record<string, number | null>;
}) {
    const t = useTranslations("Outages");
    const label = useLabel();
    // One change request holds one period.
    const requestsOne = !ceilings?.direct && !candidate;
    // The version a record was opened in stands; the evidence of a found stop may still be renewed.
    const [opened] = useState(() =>
        startingPoint(outage, stopHours, requestsOne),
    );
    const facts = candidate ? [candidate] : opened.periods;
    const known = facts.map(({ starts_at, ends_at }) => ({
        starts_at: iso(starts_at),
        ends_at: iso(ends_at),
    }));
    const periods = usePeriods(
        timezone,
        known,
        candidate?.ends_at ? "given" : opened.choice,
    );
    const [chosenEffect, setChosenEffect] = useState<Effect>();
    const effect = chosenEffect ?? candidate?.effect ?? opened.effect;
    const partial = isPartial(effect);
    const period = formPeriod(periods, partial);
    const [chosenKind, setChosenKind] = useState(opened.kind);
    const kind =
        chosenKind ??
        usualKind(effect, {
            found: !!candidate,
            ahead: period.ahead,
        });
    const standing =
        effect && !partial ? runningStop(outages, outage?.id) : undefined;
    return (
        <>
            <RadioGroup
                name="effect"
                legend={t("whatIsOut")}
                value={effect}
                options={EFFECTS.map(
                    ([value, key]) => [value, t(key)] as const,
                )}
                required
                onChange={setChosenEffect}
            />
            {standing && onShowRecord && repeats(period, standing) && (
                <StopStands
                    stop={standing}
                    timezone={timezone}
                    onShow={onShowRecord}
                />
            )}
            <LossSize
                effect={effect}
                period={period}
                outage={outage}
                outages={outages}
                timezone={timezone}
                ceilings={ceilings}
                unconfirmed={unconfirmed}
                inServiceDcMw={inServiceDcMw}
                otherInServiceDcMw={otherInServiceDcMw}
                {...panels}
            />
            <OutagePeriods
                state={periods}
                partial={partial}
                several={
                    !outage &&
                    !candidate &&
                    !requestsOne &&
                    effect === "plant_stopped" &&
                    (period.ahead || stopHours.length > 1)
                }
                leftOut={requestsOne ? stopHours.slice(1) : []}
                firstDay={ceilings?.rows.at(-1)?.first_day}
                backdated={!candidate}
            />
            <Select
                label={t("outageType")}
                name="kind"
                value={kind}
                onChange={(event) =>
                    setChosenKind(
                        INCIDENT_KINDS.find(
                            (value) => value === event.target.value,
                        ),
                    )
                }
                required
            >
                {!kind && <option value="">{t("choose")}</option>}
                {INCIDENT_KINDS.map((kind) => (
                    <option key={kind} value={kind}>
                        {label("IncidentKind", kind)}
                    </option>
                ))}
            </Select>
            <Remarks
                title={outage?.title}
                notes={outage?.notes}
                suggestedTitle={candidate?.title}
            />
        </>
    );
}

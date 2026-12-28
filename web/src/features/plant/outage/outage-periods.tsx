"use client";
import { useTranslations } from "next-intl";
import { useState } from "react";
import { DisplayError } from "@/lib/api/errors";
import { fromPlantDay, plantDay, toPlantInput } from "@/lib/format/time";
import { useFormat } from "@/lib/format/use-format";
import {
    addDays,
    dayAfter,
    firstEnd,
    isAhead,
    MS_PER_HOUR,
    wholeDayCount,
} from "@/lib/outage-days";
import { clockPeriods } from "@/lib/outages";
import type { Period } from "./model";
import { EndFields, statedEnd, toInstant, type EndChoice } from "./outage-end";
import {
    OutageTimeField,
    plantInstant,
    type PeriodFieldName,
    type Translate,
} from "./outage-time";
import styles from "./outage-editor.module.css";

const MOST_PERIODS = 12;

// Instants; the end is empty while nobody has given one.
export type KnownPeriod = { starts_at: string; ends_at: string };
// What was typed; a field left as it was follows what is known, so renewed evidence reaches it.
// `length`, in milliseconds, is what a move of the start ahead keeps; `days` keeps calendar days across DST.
type Draft = { starts?: string; ends?: string; length?: number; days?: number };
type Entry = { known: KnownPeriod; draft: Draft };

export type PeriodState = {
    timezone: string;
    openedAt: number;
    entries: Entry[];
    choice: EndChoice | undefined;
    change: (index: number, draft: Draft) => void;
    choose: (choice: EndChoice) => void;
    add: (known: KnownPeriod) => void;
    removeLast: () => void;
};

const lengthOf = ({ starts_at, ends_at }: KnownPeriod) => {
    const length = Date.parse(ends_at) - Date.parse(starts_at);
    return length > 0 ? length : undefined;
};

export function usePeriods(
    timezone: string,
    known: readonly KnownPeriod[],
    initialChoice: EndChoice | undefined,
): PeriodState {
    const [openedAt] = useState(() => Date.now());
    const [added, setAdded] = useState<KnownPeriod[]>([]);
    const [removed, setRemoved] = useState(0);
    const [drafts, setDrafts] = useState<Record<number, Draft>>({});
    // An answer stands until the evidence it was given on says something else.
    const [answer, setAnswer] = useState<{
        choice: EndChoice;
        on: typeof initialChoice;
    }>();
    const all = [...known.slice(0, known.length - removed), ...added];
    return {
        timezone,
        openedAt,
        entries: all.map((period, index) => ({
            known: period,
            draft: drafts[index] ?? {},
        })),
        choice:
            answer && answer.on === initialChoice
                ? answer.choice
                : initialChoice,
        change: (index, draft) =>
            setDrafts((current) => ({ ...current, [index]: draft })),
        choose: (choice) => setAnswer({ choice, on: initialChoice }),
        add: (period) => setAdded([...added, period]),
        removeLast: () => {
            setDrafts((current) => ({ ...current, [all.length - 1]: {} }));
            if (added.length) setAdded(added.slice(0, -1));
            else setRemoved(removed + 1);
        },
    };
}

// The period an entry stands for now, with the end a person is offered while none is typed: none for an outage that
// began before today, which may be over long since.
export function currentPeriod(
    { known, draft }: Entry,
    { timezone, openedAt }: Pick<PeriodState, "timezone" | "openedAt">,
): KnownPeriod {
    const dayOf = (moment: string | number) =>
        toPlantInput(moment, timezone).slice(0, 10);
    const starts_at =
        draft.starts === undefined
            ? known.starts_at
            : toInstant(draft.starts, timezone);
    const ends_at =
        draft.ends !== undefined
            ? toInstant(draft.ends, timezone)
            : known.ends_at ||
              (dayOf(starts_at) >= dayOf(openedAt)
                  ? firstEnd(starts_at, timezone, openedAt)
                  : "");
    return { starts_at, ends_at };
}

function movedStart(entry: Entry, starts: string, timezone: string): Draft {
    const { known, draft } = entry;
    const days =
        draft.days ??
        (draft.ends === undefined && known.ends_at
            ? wholeDayCount(known.starts_at, known.ends_at, timezone)
            : undefined);
    const length =
        draft.length ??
        (draft.ends === undefined && known.ends_at
            ? lengthOf(known)
            : undefined);
    const at = toInstant(starts, timezone);
    if ((days === undefined && length === undefined) || !at || !isAhead(at))
        return { ...draft, starts };
    const startDay = starts.slice(0, 10);
    if (days !== undefined && starts === dayStartInput(startDay, timezone)) {
        const ends = dayStartInput(addDays(startDay, days), timezone);
        if (ends) return { starts, days, length, ends };
    }
    if (length === undefined) return { ...draft, starts };
    return {
        starts,
        length,
        ends: toPlantInput(Date.parse(at) + length, timezone),
    };
}

function dayStartInput(day: string, timezone: string): string {
    return toPlantInput(fromPlantDay(day, timezone), timezone);
}

function PeriodFields({
    index,
    entry,
    state,
    partial,
    grid,
    several,
    backdated,
}: {
    index: number;
    entry: Entry;
    state: PeriodState;
    partial: boolean;
    grid?: boolean;
    several: boolean;
    backdated: boolean;
}) {
    const t = useTranslations("Outages");
    const { timezone } = state;
    const { known, draft } = entry;
    const name = (field: "starts_at" | "ends_at"): PeriodFieldName =>
        index ? `${field}_${index}` : field;
    const current = currentPeriod(entry, state);
    const startText = draft.starts ?? toPlantInput(known.starts_at, timezone);
    const endText = draft.ends ?? toPlantInput(current.ends_at, timezone);
    const ahead =
        index > 0 || (!!current.starts_at && isAhead(current.starts_at));
    const start = (text: string) =>
        state.change(index, movedStart(entry, text, timezone));
    const wholeDay = () => {
        const startDay = startText.slice(0, 10) || plantDay(timezone);
        const startAt = dayStartInput(startDay, timezone);
        if (!startAt) return;
        const hasExplicitEnd = draft.ends !== undefined || !!known.ends_at;
        const endDay =
            hasExplicitEnd && (ahead || state.choice === "given") && endText
                ? endText.slice(0, 10)
                : "";
        const alreadyDayStart =
            !!endDay &&
            endText === dayStartInput(endDay, timezone) &&
            endText > startAt;
        const endAt = alreadyDayStart
            ? endText
            : dayStartInput(
                  dayAfter(endDay >= startDay ? endDay : startDay),
                  timezone,
              );
        if (!endAt) return;
        state.choose("given");
        const startsInstant = toInstant(startAt, timezone);
        const endsInstant = toInstant(endAt, timezone);
        state.change(index, {
            starts: startAt,
            ends: endAt,
            days: wholeDayCount(startsInstant, endsInstant, timezone),
            length: lengthOf({
                starts_at: startsInstant,
                ends_at: endsInstant,
            }),
        });
    };
    return (
        <div className={styles.period}>
            <OutageTimeField
                label={t("startedAt")}
                name={name("starts_at")}
                timezone={timezone}
                value={startText}
                original={known.starts_at}
                hint={
                    backdated && !ahead && partial
                        ? t("backdateHelp")
                        : undefined
                }
                onEdit={start}
                required
            />
            <EndFields
                grid={grid}
                name={name("ends_at")}
                // A job ahead has a planned end.
                required={ahead}
                timezone={timezone}
                ends={current.ends_at}
                text={endText}
                original={known.ends_at}
                choice={state.choice}
                onChoice={state.choose}
                onEdit={(ends) => {
                    const endsInstant = toInstant(ends, timezone);
                    const hasStart =
                        draft.starts !== undefined || !!known.ends_at;
                    state.change(index, {
                        ...draft,
                        ends,
                        days: hasStart
                            ? wholeDayCount(
                                  current.starts_at,
                                  endsInstant,
                                  timezone,
                              )
                            : undefined,
                        // An end typed before its start was set belongs to no length yet.
                        length: hasStart
                            ? lengthOf({
                                  starts_at: current.starts_at,
                                  ends_at: endsInstant,
                              })
                            : undefined,
                    });
                }}
            />
            {index === 0 && !several && (
                <div className={`button-group ${styles.periods}`}>
                    <button
                        className="button secondary"
                        type="button"
                        onClick={wholeDay}
                    >
                        {t("wholeDay")}
                    </button>
                </div>
            )}
        </div>
    );
}

export function OutagePeriods({
    state,
    partial,
    grid,
    several,
    leftOut = [],
    backdated,
}: {
    state: PeriodState;
    partial: boolean;
    grid?: boolean;
    // Whether one press may record several stops ahead.
    several: boolean;
    leftOut?: readonly Period[];
    backdated: boolean;
}) {
    const t = useTranslations("Outages");
    const format = useFormat();
    const { timezone, entries } = state;
    const shown = several ? entries : entries.slice(0, 1);
    const last = shown.at(-1);
    const next = last && currentPeriod(last, state).ends_at;
    return (
        <>
            {shown.map((entry, index) => (
                <PeriodFields
                    key={index}
                    index={index}
                    entry={entry}
                    state={state}
                    partial={partial}
                    grid={grid}
                    several={several}
                    backdated={backdated}
                />
            ))}
            {leftOut.length > 0 && (
                <p className="field-hint">
                    {t("proposeSeparately", {
                        hours: clockPeriods([...leftOut], (at) =>
                            format.clock(at, timezone),
                        ),
                    })}
                </p>
            )}
            {several && (
                <div className={`button-group ${styles.periods}`}>
                    {next && shown.length < MOST_PERIODS && (
                        <button
                            className="button secondary"
                            type="button"
                            onClick={() => {
                                const starts = Date.parse(next) + MS_PER_HOUR;
                                state.add({
                                    starts_at: new Date(starts).toISOString(),
                                    ends_at: new Date(
                                        starts + MS_PER_HOUR,
                                    ).toISOString(),
                                });
                            }}
                        >
                            {t("addPeriod")}
                        </button>
                    )}
                    {shown.length > 1 && (
                        <button
                            className="button secondary"
                            type="button"
                            onClick={state.removeLast}
                        >
                            {t("removePeriod")}
                        </button>
                    )}
                </div>
            )}
        </>
    );
}

function statedPeriod(
    data: FormData,
    suffix: "" | `_${number}`,
    timezone: string,
    t: Translate,
): { starts_at: string; ends_at: string | null } {
    const name = `starts_at${suffix}` as const;
    const starts_at = plantInstant(data, name, timezone, t);
    if (!starts_at) throw new DisplayError(t("enterTheOutageStart"));
    return {
        starts_at,
        ends_at: statedEnd(data, t, {
            name: `ends_at${suffix}`,
            starts: starts_at,
            timezone,
        }),
    };
}

export function statedPeriods(data: FormData, timezone: string, t: Translate) {
    const further: Period[] = [];
    const startName = (index: number) => `starts_at_${index}`;
    for (let index = 1; data.has(startName(index)); index += 1) {
        const { starts_at, ends_at } = statedPeriod(
            data,
            `_${index}`,
            timezone,
            t,
        );
        if (ends_at) further.push({ starts_at, ends_at });
    }
    return { ...statedPeriod(data, "", timezone, t), further };
}

"use client";
import { useTranslations } from "next-intl";
import { useState } from "react";
import { toPlantInput } from "@/lib/format/time";
import { useFormat } from "@/lib/format/use-format";
import {
    firstEnd,
    isAhead,
    MS_PER_HOUR,
    PLANNING_DAYS,
} from "@/lib/outage-days";
import { clockPeriods } from "@/lib/outages";
import { plantDay } from "@/lib/format/time";
import { Field, formText } from "@/ui/form";
import { DisplayError } from "@/lib/api/errors";
import type { Period } from "./model";
import {
    EndFields,
    plantMidnight,
    statedEnd,
    toInstant,
    type EndChoice,
} from "./outage-end";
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
// `length`, in milliseconds, is what a move of the start ahead keeps.
type Draft = { starts?: string; ends?: string; length?: number };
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
    partial: boolean,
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
                  ? firstEnd(starts_at, partial, timezone, openedAt)
                  : "");
    return { starts_at, ends_at };
}

function movedStart(
    entry: Entry,
    starts: string,
    partial: boolean,
    timezone: string,
): Draft {
    const { known, draft } = entry;
    const length =
        draft.length ??
        (draft.ends === undefined && known.ends_at
            ? lengthOf(known)
            : undefined);
    const at = toInstant(starts, timezone);
    if (length === undefined || !at || !isAhead(at))
        return { ...draft, starts };
    const end = Date.parse(at) + length;
    return {
        starts,
        length,
        // Whole days stay whole over a clock change.
        ends: partial
            ? `${toPlantInput(end + 12 * MS_PER_HOUR, timezone).slice(0, 10)}T00:00`
            : toPlantInput(end, timezone),
    };
}

function PeriodFields({
    index,
    entry,
    state,
    partial,
    firstDay,
    backdated,
}: {
    index: number;
    entry: Entry;
    state: PeriodState;
    partial: boolean;
    firstDay?: string;
    backdated: boolean;
}) {
    const t = useTranslations("Outages");
    const { timezone } = state;
    const { known, draft } = entry;
    const name = (field: "starts_at" | "ends_at"): PeriodFieldName =>
        index ? `${field}_${index}` : field;
    const current = currentPeriod(entry, state, partial);
    const startText = draft.starts ?? toPlantInput(known.starts_at, timezone);
    const ahead =
        index > 0 || (!!current.starts_at && isAhead(current.starts_at));
    const start = (text: string) =>
        state.change(index, movedStart(entry, text, partial, timezone));
    return (
        <div className={styles.period}>
            {partial ? (
                <Field
                    label={t("startedAt")}
                    name={name("starts_at")}
                    type="date"
                    value={startText.slice(0, 10)}
                    min={firstDay}
                    max={plantDay(timezone, PLANNING_DAYS)}
                    hint={backdated && !ahead ? t("backdateHelp") : undefined}
                    onChange={(event) => {
                        const day = event.currentTarget.value;
                        start(day && `${day}T00:00`);
                    }}
                    required
                />
            ) : (
                <OutageTimeField
                    label={t("startedAt")}
                    name={name("starts_at")}
                    timezone={timezone}
                    value={startText}
                    original={known.starts_at}
                    onEdit={start}
                    required
                />
            )}
            <EndFields
                name={name("ends_at")}
                partial={partial}
                // A job ahead has a planned end.
                required={ahead}
                timezone={timezone}
                starts={current.starts_at}
                ends={current.ends_at}
                text={draft.ends ?? toPlantInput(current.ends_at, timezone)}
                original={known.ends_at}
                choice={state.choice}
                onChoice={state.choose}
                onEdit={(ends) =>
                    state.change(index, {
                        ...draft,
                        ends,
                        // An end typed before its start was set belongs to no length yet.
                        length:
                            draft.starts === undefined && !known.ends_at
                                ? undefined
                                : lengthOf({
                                      starts_at: current.starts_at,
                                      ends_at: toInstant(ends, timezone),
                                  }),
                    })
                }
            />
        </div>
    );
}

export function OutagePeriods({
    state,
    partial,
    several,
    leftOut = [],
    firstDay,
    backdated,
}: {
    state: PeriodState;
    partial: boolean;
    // Whether one press may record several stops ahead.
    several: boolean;
    leftOut?: readonly Period[];
    firstDay?: string;
    backdated: boolean;
}) {
    const t = useTranslations("Outages");
    const format = useFormat();
    const { timezone, entries } = state;
    const shown = several ? entries : entries.slice(0, 1);
    const last = shown.at(-1);
    const next = last && currentPeriod(last, state, partial).ends_at;
    return (
        <>
            {shown.map((entry, index) => (
                <PeriodFields
                    key={index}
                    index={index}
                    entry={entry}
                    state={state}
                    partial={partial}
                    firstDay={firstDay}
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
    partial: boolean,
    timezone: string,
    t: Translate,
): { starts_at: string; ends_at: string | null } {
    const name = `starts_at${suffix}` as const;
    const starts_at = partial
        ? formText(data, name) &&
          plantMidnight(formText(data, name), timezone, t)
        : plantInstant(data, name, timezone, t);
    if (!starts_at)
        throw new DisplayError(
            t(partial ? "chooseFirstDay" : "enterTheOutageStart"),
        );
    return {
        starts_at,
        ends_at: statedEnd(data, t, {
            name: `ends_at${suffix}`,
            starts: starts_at,
            partial,
            timezone,
        }),
    };
}

export function statedPeriods(
    data: FormData,
    partial: boolean,
    timezone: string,
    t: Translate,
) {
    const further: Period[] = [];
    const startName = (index: number) => `starts_at_${index}`;
    for (let index = 1; data.has(startName(index)); index += 1) {
        const { starts_at, ends_at } = statedPeriod(
            data,
            `_${index}`,
            partial,
            timezone,
            t,
        );
        if (ends_at) further.push({ starts_at, ends_at });
    }
    return { ...statedPeriod(data, "", partial, timezone, t), further };
}

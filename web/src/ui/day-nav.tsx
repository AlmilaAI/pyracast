"use client";
import { useTranslations } from "next-intl";
import {
    useId,
    useRef,
    useState,
    type KeyboardEvent,
    type ReactNode,
} from "react";
import { shiftDay } from "@/lib/format/time";
import { useDateEcho } from "./date-echo";

/** The arrows around a day; one without a day to lead to is disabled. */
export function DayArrows({
    previous,
    next,
    onSelect,
    children,
}: {
    previous?: string;
    next?: string;
    onSelect: (day: string) => void;
    children: ReactNode;
}) {
    const t = useTranslations("ProductionHistory");
    const arrow = (label: string, sign: string, day?: string) => (
        <button
            className="button secondary"
            type="button"
            aria-label={label}
            disabled={!day}
            onClick={() => day && onSelect(day)}
        >
            {sign}
        </button>
    );
    return (
        <div className="archive-date-nav">
            {arrow(t("previous_day"), "←", previous)}
            {children}
            {arrow(t("next_day"), "→", next)}
        </div>
    );
}

function typesDay({ key, altKey }: KeyboardEvent) {
    return (
        /^[0-9]$/.test(key) ||
        key === "Backspace" ||
        key === "Delete" ||
        (!altKey && (key === "ArrowUp" || key === "ArrowDown"))
    );
}

function opensCalendar({ key, altKey }: KeyboardEvent) {
    return key === " " || key === "F4" || (altKey && key === "ArrowDown");
}

/** Every typed digit can already make a date, so a typed day is chosen on Enter or on leaving the field. */
function DayField({
    date,
    first,
    last,
    disabled,
    onSelect,
}: {
    date: string;
    first?: string;
    last: string;
    disabled: boolean;
    onSelect: (day: string) => void;
}) {
    const t = useTranslations("ProductionHistory");
    const echoId = useId();
    const [draft, setDraft] = useState<string>();
    const typing = useRef(false);
    const current = draft ?? date;
    const dateEcho = useDateEcho(current);
    function choose(day: string | undefined) {
        typing.current = false;
        setDraft(undefined);
        if (day && day !== date) onSelect(day);
    }
    return (
        <div className="field">
            <input
                type="date"
                aria-label={t("day")}
                aria-describedby={dateEcho ? echoId : undefined}
                value={current}
                min={first}
                max={last}
                disabled={disabled}
                onPointerDown={() => {
                    typing.current = false;
                }}
                onKeyDown={(event) => {
                    if (event.key === "Enter") choose(draft);
                    else if (typesDay(event)) typing.current = true;
                    else if (opensCalendar(event)) typing.current = false;
                }}
                onChange={(event) => {
                    const day = event.target.value;
                    if (day && !typing.current) choose(day);
                    else setDraft(day);
                }}
                onBlur={() => choose(draft)}
            />
            {dateEcho && (
                <span className="field-hint field-date-echo" id={echoId}>
                    {dateEcho}
                </span>
            )}
        </div>
    );
}

export function DayNav({
    date,
    stepFrom,
    first,
    last,
    disabled = false,
    onSelect,
}: {
    date: string;
    stepFrom: string;
    first?: string;
    last: string;
    disabled?: boolean;
    onSelect: (day: string) => void;
}) {
    const step = (days: number) => {
        const day = shiftDay(stepFrom, days);
        if (first && day < first) return first;
        return day > last ? last : day;
    };
    const atFirst = !!first && stepFrom <= first;
    return (
        <DayArrows
            previous={disabled || atFirst ? undefined : step(-1)}
            next={disabled || stepFrom >= last ? undefined : step(1)}
            onSelect={onSelect}
        >
            <DayField
                date={date}
                first={first}
                last={last}
                disabled={disabled}
                onSelect={onSelect}
            />
        </DayArrows>
    );
}

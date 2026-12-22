"use client";
import { useTranslations } from "next-intl";
import type { ReactNode } from "react";
import { shiftDay } from "@/lib/format/time";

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
    const t = useTranslations("ProductionHistory");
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
            <div className="field">
                <input
                    type="date"
                    aria-label={t("day")}
                    value={date}
                    min={first}
                    max={last}
                    disabled={disabled}
                    onChange={(event) => onSelect(event.target.value)}
                />
            </div>
        </DayArrows>
    );
}

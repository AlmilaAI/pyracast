"use client";
import { useTranslations } from "next-intl";
import { shiftDay } from "@/lib/format/time";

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
    return (
        <div className="archive-date-nav">
            <button
                className="button secondary"
                type="button"
                aria-label={t("previous_day")}
                disabled={disabled || (!!first && stepFrom <= first)}
                onClick={() => onSelect(step(-1))}
            >
                ←
            </button>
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
            <button
                className="button secondary"
                type="button"
                aria-label={t("next_day")}
                disabled={disabled || stepFrom >= last}
                onClick={() => onSelect(step(1))}
            >
                →
            </button>
        </div>
    );
}

"use client";
import { useTranslations } from "next-intl";
import { shiftDay } from "@/lib/format/time";

export function DayChoice({
    date,
    today,
    onSelect,
}: {
    date: string;
    today: string;
    onSelect: (day: string) => void;
}) {
    const t = useTranslations("Forecast");
    const choices = [
        { label: "yesterday", day: shiftDay(today, -1) },
        { label: "today", day: today },
        { label: "tomorrow", day: shiftDay(today, 1) },
    ] as const;
    return (
        <div
            className="button-group day-choice"
            role="group"
            aria-label={t("forecastDay")}
        >
            {choices.map(({ label, day }) => (
                <button
                    key={label}
                    type="button"
                    className="button secondary"
                    aria-pressed={day === date}
                    onClick={() => onSelect(day)}
                >
                    {t(label)}
                </button>
            ))}
        </div>
    );
}

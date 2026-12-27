"use client";
import { useTranslations } from "next-intl";
import { shiftDay } from "@/lib/format/time";

export function DayChoice({
    day,
    today,
    onSelect,
}: {
    day: string;
    today: string;
    onSelect: (day: string) => void;
}) {
    const t = useTranslations("Forecast");
    const choices = [
        { label: "yesterday", value: shiftDay(today, -1) },
        { label: "today", value: today },
        { label: "tomorrow", value: shiftDay(today, 1) },
    ] as const;
    return (
        <div
            className="button-group day-choice"
            role="group"
            aria-label={t("forecastDay")}
        >
            {choices.map(({ label, value }) => (
                <button
                    key={label}
                    type="button"
                    className="button secondary"
                    aria-pressed={value === day}
                    // Choosing the day again would drop a chosen forecast time.
                    onClick={() => value !== day && onSelect(value)}
                >
                    {t(label)}
                </button>
            ))}
        </div>
    );
}

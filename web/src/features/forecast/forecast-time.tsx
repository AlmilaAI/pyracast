"use client";
import { useTranslations } from "next-intl";
import { Select } from "@/ui/form";

export function ForecastTimeControl({
    choices,
    value,
    onChoose,
}: {
    choices: readonly { value: string; label: string }[];
    value?: string;
    onChoose: (next: string) => void;
}) {
    const t = useTranslations("DataSource");
    return (
        <div className="forecast-time">
            <Select
                label={t("forecast_time")}
                value={value ?? ""}
                onChange={(event) => onChoose(event.target.value)}
            >
                <option value="">{t("before_filing")}</option>
                {choices.map((choice) => (
                    <option key={choice.value} value={choice.value}>
                        {choice.label}
                    </option>
                ))}
            </Select>
        </div>
    );
}

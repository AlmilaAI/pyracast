"use client";
import { useTranslations } from "next-intl";
import { useId } from "react";
import { useFieldError } from "@/ui/form";
import styles from "./outage-editor.module.css";

export function StationGrid({
    name,
    legend,
    hint,
    numbers,
    chosen,
}: {
    name: string;
    legend: string;
    hint: string;
    numbers: readonly number[];
    chosen: readonly number[];
}) {
    const t = useTranslations("Outages");
    const help = useId();
    const error = useFieldError(name);
    return (
        <fieldset
            className={styles.stations}
            aria-describedby={error ? `${help} ${help}-error` : help}
        >
            <legend>{legend}</legend>
            <p className="field-hint" id={help}>
                {hint}
            </p>
            {error && (
                <p className="field-error" id={`${help}-error`}>
                    {error}
                </p>
            )}
            <div className={styles.grid}>
                {numbers.map((number) => (
                    <label key={number} className={styles.station}>
                        <input
                            type="checkbox"
                            name={name}
                            value={number}
                            defaultChecked={chosen.includes(number)}
                            aria-label={t("station", { number })}
                        />
                        <span aria-hidden="true">{number}</span>
                    </label>
                ))}
            </div>
        </fieldset>
    );
}

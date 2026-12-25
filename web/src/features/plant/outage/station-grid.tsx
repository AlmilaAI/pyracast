"use client";
import { useTranslations } from "next-intl";
import { useId } from "react";
import { useFieldError } from "@/ui/form";
import styles from "./outage-editor.module.css";

// `day` is the day since which an open record holds the station out.
export type StationOut = { day: string; refused: boolean };

export function StationGrid({
    name,
    legend,
    hint,
    numbers,
    chosen,
    out,
}: {
    name: string;
    legend: string;
    hint: string;
    numbers: readonly number[];
    chosen: readonly number[];
    out?: ReadonlyMap<number, StationOut>;
}) {
    const t = useTranslations("Outages");
    const help = useId();
    const error = useFieldError(name);
    const dayOut = (number: number) => out?.get(number)?.day;
    const days = new Set(
        numbers.map(dayOut).filter((day) => day !== undefined),
    );
    return (
        <fieldset
            className={styles.stations}
            aria-describedby={error ? `${help} ${help}-error` : help}
        >
            <legend>{legend}</legend>
            <p className="field-hint" id={help}>
                {hint}
            </p>
            {[...days].map((day) => (
                <p key={day}>
                    {t("stationsOutSince", {
                        numbers: numbers
                            .filter((number) => dayOut(number) === day)
                            .join(", "),
                        day,
                    })}
                </p>
            ))}
            {error && (
                <p className="field-error" id={`${help}-error`}>
                    {error}
                </p>
            )}
            <div className={styles.grid}>
                {numbers.map((number) => {
                    const station = out?.get(number);
                    const disabled = !!station?.refused;
                    return (
                        <label
                            key={number}
                            className={styles.station}
                            data-out={station && ""}
                        >
                            <input
                                // A station refused after it was ticked loses its tick.
                                key={String(disabled)}
                                type="checkbox"
                                name={name}
                                value={number}
                                defaultChecked={
                                    !disabled && chosen.includes(number)
                                }
                                disabled={disabled}
                                aria-label={
                                    station
                                        ? t("stationOut", {
                                              number,
                                              day: station.day,
                                          })
                                        : t("station", { number })
                                }
                            />
                            <span aria-hidden="true">{number}</span>
                        </label>
                    );
                })}
            </div>
        </fieldset>
    );
}

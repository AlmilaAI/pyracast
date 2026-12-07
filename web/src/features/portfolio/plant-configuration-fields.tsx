"use client";
import { useTranslations } from "next-intl";
import { useId, useState } from "react";
import type { components } from "@/lib/schema";
import { Field, useFieldError } from "@/ui/form";

export type Configuration = components["schemas"]["PlantParametersOutput"];
type Mounting = Configuration["mounting_type"];
const mountings = ["tracking", "fixed"] as const satisfies readonly Mounting[];

export function mountingInput(data: FormData): Mounting {
    const mounting = mountings.find(
        (value) => value === data.get("mounting_type"),
    );
    if (!mounting) throw new Error("Choose the panel mounting.");
    return mounting;
}

export function meterPointInput(
    data: FormData,
): Configuration["measurement_basis"] {
    const value = data.get("measurement_basis");
    if (value !== "net_export" && value !== "ac_generation")
        throw new Error("Choose the meter point.");
    return value;
}

export function MountingField({ initial }: { initial?: Mounting }) {
    const t = useTranslations("PlantConfiguration");
    const [selected, setSelected] = useState(initial);
    const error = useFieldError("mounting_type");
    const id = useId();
    const notice = selected === "fixed";
    const description =
        [error && `${id}-error`, notice && `${id}-fixed`]
            .filter(Boolean)
            .join(" ") || undefined;
    return (
        <fieldset className="mounting-field" aria-describedby={description}>
            <legend>{t("mountingType")}</legend>
            <div className="mounting-options">
                {mountings.map((value) => (
                    <label key={value} className="check-field">
                        <input
                            type="radio"
                            name="mounting_type"
                            value={value}
                            checked={selected === value}
                            required
                            aria-describedby={description}
                            onChange={() => setSelected(value)}
                        />
                        {t(value)}
                    </label>
                ))}
            </div>
            {error && (
                <span className="field-error" id={`${id}-error`}>
                    {error}
                </span>
            )}
            {notice && (
                <p className="fine field-warning" id={`${id}-fixed`}>
                    {t("fixedForecastNotice")}
                </p>
            )}
        </fieldset>
    );
}

export function EicField({ initial = "" }: { initial?: string }) {
    const t = useTranslations("PlantConfiguration");
    const [value, setValue] = useState(initial);
    return (
        <Field
            label={t("eic")}
            name="eic"
            value={value}
            autoCapitalize="characters"
            spellCheck={false}
            onChange={(event) =>
                setValue(
                    event.currentTarget.value.replace(/[a-z]/g, (letter) =>
                        letter.toUpperCase(),
                    ),
                )
            }
        />
    );
}

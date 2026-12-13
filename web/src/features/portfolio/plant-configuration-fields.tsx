"use client";
import { useTranslations } from "next-intl";
import {
    useId,
    useLayoutEffect,
    useRef,
    useState,
    type RefObject,
} from "react";
import { contactEmail } from "@/lib/public-metadata";
import type { components } from "@/lib/schema";
import { Field, useFieldError } from "@/ui/form";
import { checkEic, normalizeEic, outsideMarket, upperCaseAscii } from "./eic";

export type Configuration = components["schemas"]["PlantParametersOutput"];
type Mounting = NonNullable<Configuration["mounting_type"]>;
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

export function MountingField({
    initial,
    showFixedDirectionHint = false,
}: {
    initial?: Mounting;
    showFixedDirectionHint?: boolean;
}) {
    const t = useTranslations("PlantConfiguration");
    const [selected, setSelected] = useState(initial);
    const error = useFieldError("mounting_type");
    const id = useId();
    const notice = showFixedDirectionHint && selected === "fixed";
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
                    {t("forecastNotice.undeclared_array_direction")}
                </p>
            )}
        </fieldset>
    );
}

export function EicField({
    initial = "",
    name = "eic",
    label,
    hint,
    required = false,
    validateInitial = false,
    inputRef,
    onValueChange,
}: {
    initial?: string;
    name?: string;
    label?: string;
    hint?: string;
    required?: boolean;
    validateInitial?: boolean;
    inputRef?: RefObject<HTMLInputElement | null>;
    onValueChange?: (value: string) => void;
}) {
    const t = useTranslations("PlantConfiguration");
    const [field, setField] = useState({ value: initial, checked: false });
    const ref = useRef<HTMLInputElement>(null);
    const entered = normalizeEic(field.value);
    const result =
        entered === "" ||
        (!validateInitial && entered === normalizeEic(initial))
            ? null
            : checkEic(field.value);
    const refusal =
        result?.kind === "refused"
            ? t(
                  result.reason === "characters"
                      ? "eicCharacters"
                      : result.reason === "length"
                        ? "eicLength"
                        : "eicMistyped",
                  { contact: contactEmail },
              )
            : "";
    const outside = result?.kind === "accepted" && outsideMarket(result.code);
    // Kept in a layout effect: ActionForm reads checkValidity() in its own, which runs after this one.
    useLayoutEffect(() => {
        ref.current?.setCustomValidity(refusal);
    }, [refusal]);
    return (
        <Field
            ref={(node) => {
                ref.current = node;
                if (inputRef) inputRef.current = node;
            }}
            label={label ?? t("eicCode")}
            name={name}
            required={required}
            value={field.value}
            autoCapitalize="characters"
            autoCorrect="off"
            spellCheck={false}
            autoComplete="off"
            hint={outside ? t("eicOutsideMarket") : (hint ?? t("eicHint"))}
            warningHint={outside}
            feedback={
                field.checked && refusal
                    ? { message: refusal, status: "invalid" }
                    : undefined
            }
            onChange={(event) => {
                const next = upperCaseAscii(event.currentTarget.value);
                setField({
                    ...field,
                    value: next,
                });
                onValueChange?.(next);
            }}
            onBlur={(event) => {
                const next = event.relatedTarget;
                // A send reports the code itself (onInvalid); showing it here first would move the button from under the pointer.
                const sending =
                    next instanceof HTMLButtonElement &&
                    next.type === "submit" &&
                    next.form === event.currentTarget.form;
                setField({
                    value: entered,
                    checked: field.checked || (entered !== "" && !sending),
                });
                onValueChange?.(entered);
            }}
            onInvalid={() =>
                setField((current) =>
                    current.checked ? current : { ...current, checked: true },
                )
            }
        />
    );
}

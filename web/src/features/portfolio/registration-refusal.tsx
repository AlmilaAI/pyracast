import { useTranslations } from "next-intl";
import type { Ref } from "react";
import { displayMessage } from "@/lib/api/errors";
import { useFormat } from "@/lib/format/use-format";
import { contactEmail } from "@/lib/public-metadata";
import { UnconfirmedTitle, useWriteErrorMessage } from "@/ui/form";
import { thousandsDotText } from "@/ui/thousands-dot-warning";
import { unplacedFields } from "./onboarding-steps";
import type { PowerUnit } from "./registration-draft";
import type { RegistrationState } from "./registration-state";
import type { StepError, StepErrors } from "./step-errors";

/** What a refused answer, check or send says, at its field where a step has one. */
export function useRefusalTexts({
    status,
    localErrors,
    powerUnit,
    existing,
}: {
    status: RegistrationState["status"];
    localErrors: StepErrors;
    powerUnit: PowerUnit;
    existing: boolean;
}) {
    const t = useTranslations("PlantOnboarding");
    const config = useTranslations("PlantConfiguration");
    const coord = useTranslations("CoordinateField");
    const writeErrorMessage = useWriteErrorMessage();
    const format = useFormat();

    function errorText(field: string, error: StepError): string {
        if (error === "coordinate")
            return coord(field === "latitude" ? "latitude" : "longitude");
        if (typeof error === "string") return t(error);
        if (error.kind !== "eic") {
            const dcUnit = powerUnit === "kW" ? "kWp" : "MWp";
            return thousandsDotText(
                error,
                field === "dc_capacity_mw" ? dcUnit : powerUnit,
                format,
                config,
            );
        }
        if (error.reason === "characters") return config("eicCharacters");
        if (error.reason === "length") return config("eicLength");
        return config("eicMistyped", { contact: contactEmail });
    }

    const localTexts = Object.fromEntries(
        Object.entries(localErrors).map(([field, error]) => [
            field,
            errorText(field, error),
        ]),
    );
    if (status.kind !== "error")
        return {
            fieldErrors: localTexts,
            holder: null,
            failure: "",
            unplaced: [],
        };
    const { error, fields, holder, stage } = status;
    const checkFailure = () => {
        if (holder !== null) return displayMessage(error, t("unableToCheck"));
        return Object.keys(fields).length ? "" : t("unableToCheck");
    };
    const failure =
        stage === "check"
            ? checkFailure()
            : writeErrorMessage(error, {
                  fallback: t("unableToSaveThisPlant"),
              });
    return {
        fieldErrors: { ...fields, ...localTexts },
        holder,
        failure,
        unplaced: unplacedFields(fields, existing, failure),
    };
}

export function RegistrationRefusal({
    error,
    failure,
    unplaced,
    holder,
    onOpen,
    alertRef,
    buttonRef,
}: {
    error: unknown;
    failure: string;
    unplaced: readonly [string, string][];
    holder: number | null;
    onOpen: (site: number) => void;
    alertRef: Ref<HTMLDivElement>;
    buttonRef: Ref<HTMLButtonElement>;
}) {
    const t = useTranslations("PlantOnboarding");
    return (
        <div ref={alertRef} role="alert" tabIndex={-1} className="notice error">
            <UnconfirmedTitle error={error} />
            {failure && <p>{failure}</p>}
            {unplaced.map(([field, message]) => (
                <p key={field}>{message}</p>
            ))}
            {holder !== null && (
                <button
                    ref={buttonRef}
                    type="button"
                    className="button secondary"
                    onClick={() => onOpen(holder)}
                >
                    {t("openExisting")}
                </button>
            )}
        </div>
    );
}

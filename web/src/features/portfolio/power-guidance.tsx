import { useLocale, useTranslations } from "next-intl";
import { unknownPowerText } from "@/features/plant/forecast-notice";
import { Notice } from "@/ui/ui";
import { ThousandsDotWarning } from "@/ui/thousands-dot-warning";
import {
    ambiguousPower,
    decimalPowerText,
    powerToMw,
} from "./onboarding-steps";
import type { DraftAnswers, RegistrationDraft } from "./registration-draft";

// The server's review warns from the same sizes (HIGH_DC_MW).
const highDcMw = { licensed: 1000, unlicensed: 25 } as const;

export type PowerGuidance = ReturnType<typeof usePowerGuidance>;

export function usePowerGuidance(
    { answers, powerUnit, inverterCapacityMw }: RegistrationDraft,
    fieldErrors: Readonly<Record<string, string>>,
    updateAnswers: (patch: Partial<DraftAnswers>) => void,
    focusFormField: (field: string) => void,
) {
    const t = useTranslations("PlantOnboarding");
    const locale = useLocale();
    const dcUnit = powerUnit === "kW" ? "kWp" : "MWp";
    function powerReadings(
        field: "dc_capacity_mw" | "permitted_power_mw",
        answer: "dc_capacity_text" | "permitted_power_text",
        unit: string,
    ) {
        const ambiguity = ambiguousPower(answers[answer], powerUnit, locale);
        if (!ambiguity || !fieldErrors[field]) return null;
        const choose = (text: string) => {
            updateAnswers({ [answer]: text });
            focusFormField(field);
        };
        return (
            <ThousandsDotWarning
                issue={ambiguity}
                unit={unit}
                onUseWhole={choose}
                onConfirm={(_typed, decimal) =>
                    choose(decimalPowerText(decimal, powerUnit, locale))
                }
            />
        );
    }

    const dcMw = powerToMw(answers.dc_capacity_text, powerUnit, locale);
    const permittedMw =
        answers.permitted_power_mode === "enter"
            ? powerToMw(answers.permitted_power_text, powerUnit, locale)
            : undefined;
    const licenceKind =
        answers.licence_choice === "licensed" ? "licensed" : "unlicensed";
    const powerWaits =
        answers.permitted_power_mode === "not_sure" &&
        (answers.licence_choice !== "unlicensed_own_site" ||
            inverterCapacityMw === undefined);
    const permittedNotSureNotice = powerWaits ? (
        <Notice>
            {answers.licence_choice === "unlicensed_own_site"
                ? t("unknownInverterNotice")
                : unknownPowerText(
                      t,
                      {
                          missing_field:
                              answers.licence_choice === "licensed"
                                  ? "licence_power"
                                  : "agreement_power",
                      },
                      {
                          locale,
                          surface: "registration",
                          canWrite: true,
                      },
                  )}
        </Notice>
    ) : undefined;
    const dcHighWarning =
        dcMw !== undefined &&
        !Number.isNaN(dcMw) &&
        dcMw > highDcMw[licenceKind]
            ? t("warningDcHigh", { kind: licenceKind })
            : undefined;
    const permittedAboveWarning =
        dcMw !== undefined &&
        !Number.isNaN(dcMw) &&
        permittedMw !== undefined &&
        !Number.isNaN(permittedMw) &&
        permittedMw > dcMw
            ? t("warningPermittedAbovePanels", { kind: licenceKind })
            : undefined;

    return {
        dcHighWarning,
        permittedAboveWarning,
        permittedNotSureNotice,
        dcReadings: powerReadings("dc_capacity_mw", "dc_capacity_text", dcUnit),
        permittedReadings: powerReadings(
            "permitted_power_mw",
            "permitted_power_text",
            powerUnit,
        ),
    };
}

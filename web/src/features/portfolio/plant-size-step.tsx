import { useLocale, useTranslations } from "next-intl";
import { useFormat } from "@/lib/format/use-format";
import { Field } from "@/ui/form";
import { Notice } from "@/ui/ui";
import { ChoiceCards } from "./choice-cards";
import {
    DcPowerFields,
    PermittedPowerFields,
    EquipmentFields,
} from "./onboarding-step-fields";
import type {
    DraftAnswers,
    PowerUnit,
    ZeroExportDeviceValue,
} from "./registration-draft";
import { otherUnitPower } from "./onboarding-steps";
import type { PowerGuidance } from "./power-guidance";

const ZERO_EXPORT_OPTIONS: readonly ZeroExportDeviceValue[] = [
    "no",
    "yes",
    "not_sure",
];

export function PlantSizeStep({
    answers,
    updateAnswers,
    fieldErrors,
    today,
    powerUnit,
    guidance,
    changePowerUnit,
}: {
    answers: DraftAnswers;
    updateAnswers: (patch: Partial<DraftAnswers>) => void;
    fieldErrors: Readonly<Record<string, string>>;
    today: string;
    powerUnit: PowerUnit;
    guidance: PowerGuidance;
    changePowerUnit: (unit: PowerUnit) => void;
}) {
    const t = useTranslations("PlantOnboarding");
    const locale = useLocale();
    const format = useFormat();
    const {
        dcHighWarning,
        permittedAboveWarning,
        dcReadings,
        permittedReadings,
        permittedNotSureNotice,
    } = guidance;
    const dcOther = otherUnitPower(answers.dc_capacity_text, powerUnit, locale);
    const dcEquivalent = dcOther
        ? `= ${format.recorded(dcOther.value)}\u00a0${dcOther.unit}p`
        : undefined;
    const permittedOther =
        answers.permitted_power_mode === "enter"
            ? otherUnitPower(answers.permitted_power_text, powerUnit, locale)
            : null;
    const permittedEquivalent = permittedOther
        ? `= ${format.recorded(permittedOther.value)}\u00a0${permittedOther.unit}`
        : undefined;
    return (
        <div className="onboarding-fields">
            <DcPowerFields
                powerUnit={powerUnit}
                value={answers.dc_capacity_text}
                equivalent={dcEquivalent}
                warning={dcHighWarning}
                error={fieldErrors.dc_capacity_mw}
                readings={dcReadings}
                onChangeUnit={changePowerUnit}
                onChangeValue={(dc_capacity_text) =>
                    updateAnswers({ dc_capacity_text })
                }
            />
            <PermittedPowerFields
                licensed={answers.licence_choice === "licensed"}
                powerUnit={powerUnit}
                mode={answers.permitted_power_mode}
                text={answers.permitted_power_text}
                equivalent={permittedEquivalent}
                warning={permittedAboveWarning}
                error={fieldErrors.permitted_power_mw}
                readings={permittedReadings}
                notSureNotice={permittedNotSureNotice}
                onModeChange={(permitted_power_mode) =>
                    updateAnswers({
                        permitted_power_mode,
                        permitted_power_text:
                            permitted_power_mode === "enter"
                                ? answers.permitted_power_text
                                : "",
                    })
                }
                onTextChange={(permitted_power_text) =>
                    updateAnswers({ permitted_power_text })
                }
            />
            {answers.licence_choice === "unlicensed_own_site" && (
                <ChoiceCards
                    name="zero_export_device"
                    legend={t("zeroExportQuestion")}
                    value={answers.zero_export_device}
                    onChange={(zero_export_device) =>
                        updateAnswers({
                            zero_export_device,
                        })
                    }
                    error={fieldErrors.zero_export_device}
                    options={ZERO_EXPORT_OPTIONS.map((option) => ({
                        value: option,
                        label: t(`zeroExportOption.${option}`),
                    }))}
                />
            )}
            {answers.zero_export_device === "yes" && (
                <Notice>{t("zeroExportLimitForecastNotice")}</Notice>
            )}
            <Field
                type="date"
                name="production_start"
                label={t("productionStartLabel")}
                hint={t("productionStartHint")}
                max={today}
                value={answers.production_start}
                onChange={(event) =>
                    updateAnswers({
                        production_start: event.currentTarget.value,
                    })
                }
            />
            <EquipmentFields
                value={answers.site_equipment}
                error={fieldErrors.site_equipment}
                onChange={(site_equipment) => updateAnswers({ site_equipment })}
            />
        </div>
    );
}

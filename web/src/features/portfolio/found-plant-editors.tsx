"use client";
import { useTranslations } from "next-intl";
import type { ReactNode } from "react";
import { Field } from "@/ui/form";
import { normalizeEic } from "@/lib/eic";
import {
    CoordinateFields,
    DcPowerFields,
    ENDING_SCHEMES,
    EquipmentFields,
    MountFields,
    PermittedPowerFields,
    SCHEME_OPTIONS,
    SellerFields,
} from "./onboarding-step-fields";
import { EicField } from "./plant-configuration-fields";
import type {
    DraftAnswers,
    MountCardValue,
    PanelDirectionValue,
    PowerUnit,
    RegistrationSchemeValue,
} from "./registration-draft";
import styles from "./found-plant-review.module.css";

export type InlineField =
    | "name"
    | "location"
    | "mount"
    | "eic"
    | "seller"
    | "scheme"
    | "dc_capacity_mw"
    | "permitted_power_mw"
    | "production_start"
    | "site_equipment";

export type FoundEditorHandlers = {
    answers: DraftAnswers;
    powerUnit: PowerUnit;
    fieldErrors: Readonly<Record<string, string>>;
    today: string;
    coordKey: number;
    dcEquivalent?: string;
    permittedEquivalent?: string;
    dcHighWarning?: string;
    permittedAboveWarning?: string;
    dcReadings?: ReactNode;
    permittedReadings?: ReactNode;
    permittedNotSureNotice?: ReactNode;
    onUpdateAnswers: (patch: Partial<DraftAnswers>, editedKey?: string) => void;
    onChangeMountCard: (next: MountCardValue) => void;
    onChangeDirection: (next: PanelDirectionValue) => void;
    onChangePowerUnit: (next: PowerUnit) => void;
};

export function FoundFieldControl({
    field,
    handlers,
}: {
    field: InlineField;
    handlers: FoundEditorHandlers;
}) {
    const t = useTranslations("PlantOnboarding");
    const config = useTranslations("PlantConfiguration");
    const {
        answers,
        powerUnit,
        fieldErrors,
        today,
        coordKey,
        onUpdateAnswers,
    } = handlers;

    switch (field) {
        case "name":
            return (
                <Field
                    name="name"
                    label={config("plantName")}
                    maxLength={200}
                    value={answers.name}
                    onChange={(event) =>
                        onUpdateAnswers(
                            { name: event.currentTarget.value },
                            "name",
                        )
                    }
                />
            );
        case "location":
            return (
                <CoordinateFields
                    latitude={answers.latitude}
                    longitude={answers.longitude}
                    resetKey={coordKey}
                    onChange={(axis, value) =>
                        onUpdateAnswers({ [axis]: value }, "location")
                    }
                />
            );
        case "mount":
            return (
                <div className="onboarding-fields">
                    <MountFields
                        mountCard={answers.mount_card}
                        direction={answers.direction}
                        mountOther={answers.mount_other}
                        mountError={fieldErrors.mount_card}
                        directionError={fieldErrors.direction}
                        onChangeMountCard={handlers.onChangeMountCard}
                        onChangeDirection={handlers.onChangeDirection}
                        onChangeMountOther={(mount_other) =>
                            onUpdateAnswers({ mount_other }, "mount")
                        }
                    />
                </div>
            );
        case "eic":
            return (
                <EicField
                    initial={answers.eic}
                    label={t("marketCodeLabel")}
                    hint={t("marketCodeHint")}
                    validateInitial
                    onValueChange={(next) => {
                        const sameListed =
                            normalizeEic(next) === normalizeEic(answers.eic) &&
                            Boolean(answers.eic_registered_name);
                        onUpdateAnswers(
                            {
                                eic: next,
                                ...(sameListed
                                    ? {}
                                    : { eic_registered_name: "" }),
                            },
                            "eic",
                        );
                    }}
                />
            );
        case "seller":
            return (
                <div className="onboarding-fields">
                    <SellerFields
                        seller={answers.seller}
                        sellerOther={answers.seller_other}
                        error={fieldErrors.seller}
                        onChangeSeller={(seller) =>
                            onUpdateAnswers(
                                {
                                    seller,
                                    seller_other:
                                        seller === "other"
                                            ? answers.seller_other
                                            : "",
                                },
                                "seller",
                            )
                        }
                        onChangeSellerOther={(seller_other) =>
                            onUpdateAnswers({ seller_other }, "seller")
                        }
                    />
                </div>
            );
        case "scheme":
            return (
                <div className="onboarding-fields">
                    <div className="field">
                        <label htmlFor="found-scheme-select">
                            {t("schemeLabel")}
                        </label>
                        <select
                            id="found-scheme-select"
                            name="scheme"
                            value={answers.scheme}
                            onChange={(event) => {
                                const next = event.currentTarget.value as
                                    RegistrationSchemeValue | "";
                                onUpdateAnswers(
                                    {
                                        scheme: next,
                                        scheme_ends_on: ENDING_SCHEMES.has(next)
                                            ? answers.scheme_ends_on
                                            : "",
                                    },
                                    "scheme",
                                );
                            }}
                        >
                            <option value="">{t("schemeNotKnown")}</option>
                            {SCHEME_OPTIONS.map((option) => (
                                <option key={option} value={option}>
                                    {t(`schemeOption.${option}`)}
                                </option>
                            ))}
                        </select>
                        <span className="field-hint">
                            {t("schemeOptionalHint")}
                        </span>
                    </div>
                    {ENDING_SCHEMES.has(answers.scheme) && (
                        <Field
                            type="date"
                            name="scheme_ends_on"
                            label={t("schemeEndsOnLabel")}
                            hint={t("schemeEndsOnHint")}
                            value={answers.scheme_ends_on}
                            onChange={(event) =>
                                onUpdateAnswers(
                                    {
                                        scheme_ends_on:
                                            event.currentTarget.value,
                                    },
                                    "scheme",
                                )
                            }
                        />
                    )}
                </div>
            );
        case "dc_capacity_mw":
            return (
                <div className="onboarding-fields">
                    <DcPowerFields
                        powerUnit={powerUnit}
                        value={answers.dc_capacity_text}
                        equivalent={handlers.dcEquivalent}
                        warning={handlers.dcHighWarning}
                        error={fieldErrors.dc_capacity_mw}
                        readings={handlers.dcReadings}
                        onChangeUnit={handlers.onChangePowerUnit}
                        onChangeValue={(dc_capacity_text) =>
                            onUpdateAnswers(
                                { dc_capacity_text },
                                "dc_capacity_mw",
                            )
                        }
                    />
                </div>
            );
        case "permitted_power_mw":
            return (
                <PermittedPowerFields
                    licensed
                    powerUnit={powerUnit}
                    mode={answers.permitted_power_mode}
                    text={answers.permitted_power_text}
                    equivalent={handlers.permittedEquivalent}
                    warning={handlers.permittedAboveWarning}
                    error={fieldErrors.permitted_power_mw}
                    readings={handlers.permittedReadings}
                    notSureNotice={handlers.permittedNotSureNotice}
                    onModeChange={(permitted_power_mode) =>
                        onUpdateAnswers(
                            {
                                permitted_power_mode,
                                permitted_power_text:
                                    permitted_power_mode === "enter"
                                        ? answers.permitted_power_text
                                        : "",
                            },
                            "permitted_power_mw",
                        )
                    }
                    onTextChange={(permitted_power_text) =>
                        onUpdateAnswers(
                            { permitted_power_text },
                            "permitted_power_mw",
                        )
                    }
                />
            );
        case "production_start":
            return (
                <Field
                    type="date"
                    name="production_start"
                    label={t("productionStartLabel")}
                    hint={t("productionStartHint")}
                    max={today}
                    value={answers.production_start}
                    onChange={(event) =>
                        onUpdateAnswers(
                            { production_start: event.currentTarget.value },
                            "production_start",
                        )
                    }
                />
            );
        case "site_equipment":
            return (
                <EquipmentFields
                    value={answers.site_equipment}
                    error={fieldErrors.site_equipment}
                    onChange={(site_equipment) =>
                        onUpdateAnswers({ site_equipment })
                    }
                />
            );
    }
}

export function FoundInlineEditor({
    field,
    handlers,
    onDone,
}: {
    field: InlineField;
    handlers: FoundEditorHandlers;
    onDone: () => void;
}) {
    const t = useTranslations("PlantOnboarding");
    return (
        <div className={styles.inlinePanel}>
            <FoundFieldControl field={field} handlers={handlers} />
            <div className="button-group">
                <button
                    type="button"
                    className="button secondary"
                    onClick={onDone}
                >
                    {t("doneEditing")}
                </button>
            </div>
        </div>
    );
}
